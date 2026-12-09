"""Slice 1: the device, with its site, location, rack, role, type and platform.

Building (D17): one Diode Device entity. Reference objects are sent by name
only (plus what places them: a rack's site and location, a site's region),
so an existing one is matched and left as it is; only the device and its
platform are described in full. The device type is imported from the library
beforehand (D29) and referred to by its NetBox model, never described, so the
imported type (and its templates) is never changed.

Checking (D18, D19, D29), before ingest:
- the `chassis_serial` custom field exists, on devices, and is unique;
- the device type is in NetBox: found by manufacturer and part number (the
  model the device reports), since the model name is only a display name;
- which existing device this one is: by name in its site, and by chassis
  serial anywhere. Diode matches the same way, name first: a different name
  with a known serial is a rename, a known name with a new serial is a
  chassis swap, and two different devices is an error;
- the rack units it will occupy are free.

Verifying (D20), after ingest: NetBox is read back until the device matches
what was sent, since Diode only queues requests.
"""

import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxlabs.diode.sdk.ingester import (
    CustomFieldValue,
    Device,
    DeviceRole,
    DeviceType,
    Entity,
    Location,
    Manufacturer,
    Platform,
    Rack,
    Site,
    VirtualChassis,
)

from netboxsync.config import Creatable, DeviceFile
from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput, short_model
from netboxsync.netbox import (
    CHASSIS_SERIAL_FIELD,
    CheckReport,
    DeviceRecord,
    DeviceTypeRecord,
    NetBoxReader,
    Ref,
)
from netboxsync.snapshot import GetterStatus

log = logging.getLogger(__name__)

#: NetBox's defaults for a device type that doesn't say.
DEFAULT_U_HEIGHT = 1.0
DEFAULT_FULL_DEPTH = True
#: NetBox's defaults for a rack that doesn't say, as a new rack gets (dcim/constants.py).
DEFAULT_RACK_HEIGHT = 42
DEFAULT_STARTING_UNIT = 1
#: Guards the walk up a location's parents against a loop.
MAX_LOCATION_DEPTH = 20


def platform_family(inp: IngestInput) -> str:
    """E.g. "Cisco NX-OS" (D10)."""
    return f"{inp.facts.vendor} {inp.driver.os_family}"


def platform_name(inp: IngestInput) -> str:
    """E.g. "Cisco NX-OS 10.4(5)" (D10)."""
    return f"{platform_family(inp)} {inp.facts.os_version}"


def slugify(name: str) -> str:
    """The slug NetBox and Diode make from a name (Django's slugify)."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"[-\s]+", "-", text).strip("-_")


def location_path(df: DeviceFile, reader: NetBoxReader) -> tuple[Ref, ...]:
    """The device file's location in NetBox, then its parents up to the top."""
    if not df.location:
        return ()
    sites = reader.find(Creatable.SITE, df.site)
    if len(sites) != 1:
        return ()
    found = reader.find(Creatable.LOCATION, df.location, site_id=sites[0].id)
    if len(found) != 1:
        return ()
    path = [found[0]]
    while path[-1].parent_id is not None and len(path) <= MAX_LOCATION_DEPTH:
        parent = reader.get(Creatable.LOCATION, path[-1].parent_id)
        if parent is None:
            break
        path.append(parent)
    return tuple(path)


def _location(inp: IngestInput) -> Location | None:
    """The location, always with a slug.

    Diode matches a location without a slug by the slug it makes from the
    name, in any site: a new "Hall-A" in one site would take over another
    site's "Hall-A" and move it (plugin 1.18.1, AutoSlugMatcher). With a slug
    it matches by name or slug within the site, as NetBox's constraints do.
    An existing location is sent as NetBox has it, parents included, so it
    isn't changed; a new one gets the slug made from its name.
    """
    df = inp.device_file
    if not df.location:
        return None
    site = Site(name=df.site)
    if not inp.location_path:
        return Location(name=df.location, slug=slugify(df.location) or None, site=site)
    location = None
    for ref in reversed(inp.location_path):
        location = Location(name=ref.name, slug=ref.slug, site=site, parent=location)
    return location


def build(inp: IngestInput) -> list[Any]:
    df, facts = inp.device_file, inp.facts
    manufacturer = Manufacturer(name=facts.vendor)
    location = _location(inp)
    device = Device(
        name=facts.hostname,
        serial=inp.serial,
        status=df.status.value,
        site=Site(name=df.site, region=df.region),
        location=location,
        rack=Rack(name=df.rack, site=Site(name=df.site), location=location) if df.rack else None,
        position=df.position,
        face=df.face,
        role=DeviceRole(name=df.role),
        # The part number is sent too, but Diode matches on model, so the
        # check makes sure the type exists and supplies its model.
        device_type=DeviceType(
            model=inp.device_type.model if inp.device_type else None,
            # The type's own, so a type found by the older model isn't changed.
            part_number=inp.device_type.part_number if inp.device_type else inp.model,
            manufacturer=manufacturer,
        ),
        platform=Platform(
            name=platform_name(inp),
            manufacturer=manufacturer,
            parent=Platform(name=platform_family(inp), manufacturer=manufacturer),
        ),
        custom_fields={
            CHASSIS_SERIAL_FIELD: CustomFieldValue(text=inp.serial),
            **_vpc_domain(inp),
        },
        tags=[TAG],
        **stack_fields(inp, inp.stack[0]) if inp.stack else {},
    )
    return [Entity(device=device)]


def _vpc_domain(inp: IngestInput) -> dict[str, Any]:
    from netboxsync import vpc  # vpc imports cables, which imports this module's users

    return vpc.device_fields(inp)


def stack_fields(inp: IngestInput, member: Any) -> dict[str, Any]:
    """A stack member's virtual chassis, by name only, and position (D44).

    The chassis is never sent with its master: Diode matches a chassis by its
    master, so a new master after a failover would make a second one. The
    master is set through the NetBox API afterwards.
    """
    return {
        "virtual_chassis": VirtualChassis(name=inp.facts.hostname),
        "vc_position": member.number,
        "vc_priority": member.priority,
    }


# -- checking --------------------------------------------------------------


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """Add the device checks to a report from `check_device_file`."""
    if not _check_custom_field(reader, report):
        return
    _check_device_type(inp, reader, report)
    site = _existing(reader, Creatable.SITE, inp.device_file.site)
    current = _identify(inp, reader, site, report)
    _check_rack_space(inp, reader, site, current, report)


def _check_custom_field(reader: NetBoxReader, report: CheckReport) -> bool:
    cf = reader.custom_field(CHASSIS_SERIAL_FIELD)
    problems = []
    if cf is None:
        problems.append("doesn't exist")
    else:
        if "dcim.device" not in cf.object_types:
            problems.append("isn't on devices")
        if cf.type != "text":
            problems.append(f"is of type {cf.type!r}, not 'text'")
        if not cf.unique:
            problems.append("isn't unique")
    if problems:
        report.errors.append(
            f"custom field {CHASSIS_SERIAL_FIELD!r} {', '.join(problems)}: create it in NetBox "
            "(Customization > Custom Fields: object type Device, type Text, Unique); "
            "without it a renamed device would be created a second time"
        )
        return False
    return True


def netbox_device_types(inp: IngestInput, reader: NetBoxReader) -> list[DeviceTypeRecord]:
    """NetBox's types with this device's manufacturer and part number (its model).

    A type imported before the model came from the inventory may have the
    shorter `show version` model as its part number: it's found by that too.
    """
    vendor = inp.facts.vendor
    for part_number in dict.fromkeys(p for p in (inp.model, short_model(inp.snapshot)) if p):
        found = [
            t
            for t in reader.device_types(part_number=part_number)
            if t.manufacturer == vendor and t.part_number == part_number
        ]
        if found:
            return found
    return []


def _check_device_type(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    what = f"device type {inp.facts.vendor} {inp.model!r}"
    found = netbox_device_types(inp, reader)
    if not found:
        report.errors.append(
            f"{what} isn't in NetBox (looked up by part number); ingest imports it "
            "(import-types on its own), but not on a dry run or when the import failed"
        )
    elif len(found) > 1:
        report.errors.append(
            f"{what} matches {len(found)} device types by part number ("
            + ", ".join(f"#{t.id} {t.model!r}" for t in found)
            + "); delete the extra ones"
        )
    elif found[0].part_number != inp.model:
        t = found[0]
        report.warnings.append(
            f"{what} is NetBox's #{t.id} {t.model!r}, found by part number {t.part_number!r} "
            f"(show version's model); the inventory says {inp.model!r}: set the type's part "
            "number to that in NetBox"
        )
    if len(found) == 1 and found[0].interface_template_count == 0:
        report.warnings.append(
            f"{what} is NetBox's #{found[0].id} {found[0].model!r}, which has no interfaces: "
            "a new device gets none. If Diode created it, delete it and run import-types"
        )


def _existing(reader: NetBoxReader, kind: Creatable, name: str, site_id: int | None = None) -> Any:
    found = reader.find(kind, name, site_id=site_id)
    return found[0] if len(found) == 1 else None


def _identify(
    inp: IngestInput, reader: NetBoxReader, site: Any, report: CheckReport
) -> DeviceRecord | None:
    """The existing device this one will update, or None if it will be created."""
    hostname, serial = inp.facts.hostname, inp.serial
    gone = {p.id for p in inp.discarded}  # deleted before the device is sent (D41)
    by_name = [
        d
        for d in (reader.devices(name=hostname, site_id=site.id) if site is not None else [])
        if d.id not in gone
    ]
    by_serial = [d for d in reader.devices(chassis_serial=serial) if d.id not in gone]

    if len(by_name) > 1 or len(by_serial) > 1:
        report.errors.append(
            f"device {hostname!r} / chassis serial {serial!r} matches several devices: "
            + ", ".join(_describe(d) for d in [*by_name, *by_serial])
        )
        return None
    named = by_name[0] if by_name else None
    serialed = by_serial[0] if by_serial else None

    adopting = inp.adopting
    if (
        adopting is not None
        and (named is None or named.id == adopting.id)
        and (serialed is None or serialed.id == adopting.id)
    ):
        return adopting  # reported by the adoption check (D41 b2)

    if named is not None and serialed is not None and named.id != serialed.id:
        report.errors.append(
            f"device {hostname!r} exists as {_describe(named)}, but chassis serial {serial!r} "
            f"belongs to {_describe(serialed)}; resolve it in NetBox (delete or fix one)"
        )
        return None
    if serialed is not None:
        changes = []
        if serialed.name != hostname:
            changes.append(f"rename from {serialed.name!r}")
        if serialed.site != inp.device_file.site:
            changes.append(f"move from site {serialed.site!r}")
        report.updates.append(
            f"device {hostname!r} ({_describe(serialed)})"
            + (f": {', '.join(changes)}" if changes else "")
        )
        if serialed.serial != serial:
            # chassis_serial is right, so `serial` was edited in NetBox (D21).
            report.warnings.append(
                f"device {hostname!r}: serial in NetBox is {serialed.serial!r}, the device "
                f"reports {serial!r}; it will be overwritten"
            )
        return serialed
    if named is not None:
        if named.name != hostname:
            # Found only by a case-insensitive name: Diode wouldn't match it,
            # and NetBox would refuse a second device with that name.
            report.errors.append(
                f"device {hostname!r} not found, but {_describe(named)} differs only by case "
                f"and has another chassis serial ({named.chassis_serial!r}); rename it in NetBox"
            )
            return None
        report.updates.append(
            f"device {hostname!r} ({_describe(named)}): chassis serial changes from "
            f"{named.chassis_serial!r} to {serial!r} (chassis replaced?)"
        )
        return named
    report.creates.append(f"device {hostname!r} (chassis serial {serial!r})")
    return None


def _describe(device: DeviceRecord) -> str:
    return f"#{device.id} {device.name!r} in site {device.site!r}"


@dataclass(frozen=True)
class _Size:
    u_height: float
    is_full_depth: bool


def _our_size(inp: IngestInput) -> _Size:
    """The NetBox type's size, else NetBox's defaults (the check reports a missing type)."""
    t = inp.device_type
    if t is None:
        return _Size(DEFAULT_U_HEIGHT, DEFAULT_FULL_DEPTH)
    return _Size(t.u_height, t.is_full_depth)


def _check_rack_space(
    inp: IngestInput,
    reader: NetBoxReader,
    site: Any,
    current: DeviceRecord | None,
    report: CheckReport,
) -> None:
    df = inp.device_file
    if df.rack is None or df.position is None or site is None:
        return
    exclude = {current.id} if current is not None else set()
    check_space(reader, site.id, df.rack, df.position, df.face, _our_size(inp), exclude, report)


def size_of_type(t: DeviceTypeRecord | None) -> _Size:
    return _Size(t.u_height, t.is_full_depth) if t else _Size(DEFAULT_U_HEIGHT, DEFAULT_FULL_DEPTH)


def check_space(
    reader: NetBoxReader,
    site_id: int,
    rack_name: str,
    position: float,
    face: str | None,
    ours: _Size,
    exclude: set[int],
    report: CheckReport,
    who: str = "",
) -> None:
    """The device fits inside the rack (D39) and its units are free: devices
    with ids in `exclude` (itself, its stack) aren't in the way."""
    rack = _existing(reader, Creatable.RACK, rack_name, site_id)
    _check_fits(rack_name, position, ours.u_height, rack, report, who)
    if rack is None or face is None:
        return  # a new rack is empty
    if ours.u_height == 0:
        return
    our_units = (position, position + ours.u_height)

    types: dict[int, DeviceTypeRecord | None] = {}

    def size_of(device: DeviceRecord) -> _Size:
        if device.device_type_id is None:
            return _Size(DEFAULT_U_HEIGHT, DEFAULT_FULL_DEPTH)
        if device.device_type_id not in types:
            found = reader.device_types(type_id=device.device_type_id)
            types[device.device_type_id] = found[0] if found else None
        t = types[device.device_type_id]
        return _Size(t.u_height, t.is_full_depth) if t else _Size(DEFAULT_U_HEIGHT, True)

    for other in reader.devices(rack_id=rack.id):
        if other.id in exclude:
            continue
        if other.position is None:
            continue
        theirs = size_of(other)
        if theirs.u_height == 0:
            continue
        their_units = (other.position, other.position + theirs.u_height)
        overlaps = our_units[0] < their_units[1] and their_units[0] < our_units[1]
        same_side = ours.is_full_depth or theirs.is_full_depth or other.face == face
        if overlaps and same_side:
            report.errors.append(
                f"{who}rack {rack_name!r} {_units(position, ours.u_height, face)} overlaps "
                f"{_describe(other)} at {_units(other.position, theirs.u_height, other.face)}"
            )


def _check_fits(
    name: str,
    position: float,
    u_height: float,
    rack: Ref | None,
    report: CheckReport,
    who: str = "",
) -> None:
    """The device must fit inside the rack's units, or NetBox refuses it.

    Diode doesn't check: the device would never appear and the read-back would
    time out. A new rack gets NetBox's defaults.
    """
    height = rack.u_height if rack is not None and rack.u_height else DEFAULT_RACK_HEIGHT
    start = rack.starting_unit if rack is not None and rack.starting_unit else DEFAULT_STARTING_UNIT
    top = start + height  # the first unit above the rack
    if start <= position and position + max(u_height, 0.5) <= top:
        return
    size = f"a {u_height:g}U device" if u_height else "a device"
    highest = top - max(u_height, 1)
    which = f"rack {name!r}" if rack is not None else f"new rack {name!r} (NetBox's default)"
    report.errors.append(
        f"{who}position U{position:g} is outside {which}: it has {height}U, "
        f"U{start}-U{top - 1}, "
        f"so {size} can go at U{start}-U{highest:g}"
    )


def _units(position: float, u_height: float, face: str | None) -> str:
    return f"U{position:g} ({u_height:g}U, {face or 'no face'})"


# -- verifying -------------------------------------------------------------


def expected(inp: IngestInput) -> dict[str, Any]:
    """What NetBox should show for the device once Diode has applied the ingest.

    Fields the device file leaves out (location, rack, position, face) aren't
    sent, so NetBox keeps whatever it had; they aren't compared either.
    """
    df, facts = inp.device_file, inp.facts
    fields: dict[str, Any] = {
        "name": facts.hostname,
        "serial": inp.serial,
        "chassis_serial": inp.serial,
        "status": df.status.value,
        "site": df.site,
        "location": df.location,
        "rack": df.rack,
        "position": df.position,
        "face": df.face,
        "role": df.role,
        "device_type": inp.device_type.model if inp.device_type else None,
        "platform": platform_name(inp),
    }
    if inp.snapshot.status("vpc_status") is GetterStatus.OK:
        fields["vpc_domain"] = inp.snapshot.get("vpc_status").domain_id
    if inp.stack:
        fields["virtual_chassis"] = facts.hostname
        fields["vc_position"] = inp.stack[0].number
    return {k: v for k, v in fields.items() if v is not None}


@dataclass(frozen=True)
class VerifyResult:
    device: DeviceRecord | None
    #: field -> (expected, in NetBox); empty when everything matches.
    differences: dict[str, tuple[Any, Any]]

    @property
    def ok(self) -> bool:
        return self.device is not None and not self.differences


def verify(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> VerifyResult:
    """Read the device back (by chassis serial) until it matches, or `timeout`."""
    want = expected(inp)
    deadline = clock() + timeout
    while True:
        result = _compare(want, reader.devices(chassis_serial=inp.serial))
        if result.ok or clock() >= deadline:
            return result
        log.debug("device not applied yet: %s", result.differences or "not found")
        sleep(interval)


def _compare(want: dict[str, Any], found: list[DeviceRecord]) -> VerifyResult:
    if len(found) != 1:
        return VerifyResult(None, {})
    device = found[0]
    differences = {
        key: (value, getattr(device, key))
        for key, value in want.items()
        if getattr(device, key) != value
    }
    return VerifyResult(device, differences)
