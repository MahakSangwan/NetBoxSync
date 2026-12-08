"""IOS switch stacks as NetBox virtual chassis (D44)."""

import re
import time
from collections.abc import Callable
from typing import Any

from netboxlabs.diode.sdk.ingester import (
    CustomFieldValue,
    Device,
    DeviceRole,
    DeviceType,
    Entity,
    Manufacturer,
    Platform,
    Rack,
    Site,
)

from netboxsync import devices
from netboxsync.config import Creatable
from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput
from netboxsync.netbox import (
    CHASSIS_SERIAL_FIELD,
    CheckReport,
    DeviceRecord,
    NetBoxError,
    NetBoxReader,
)
from netboxsync.netbox_write import StackWriter

#: NetBox's placeholder in component template names (v4.6.0 dcim/constants.py).
VC_POSITION_RE = re.compile(r"\{vc_position(?::([^}]*))?\}")
#: A member's own port: three numbers, the first the switch number. Names
#: starting with plain "Ethernet" are NX-OS's (and FEX types', D30): left alone.
_MEMBER_PORT = re.compile(r"^(?!Ethernet\d)([A-Za-z-]+)1/(\d+/\d+)$")


def template_name(name: str) -> str:
    """ "GigabitEthernet1/0/1" -> "GigabitEthernet{vc_position:1}/0/1"; others as they are.

    NetBox fills the placeholder in when it creates a device: its position in a
    virtual chassis, else 1. So one type names any stack member's ports (D44).
    """
    m = _MEMBER_PORT.match(name)
    return f"{m.group(1)}{{vc_position:1}}/{m.group(2)}" if m else name


def resolve(name: str, position: int | None = None) -> str:
    """A template name as NetBox makes it for a device at `position` (None: no
    virtual chassis), as `_resolve_vc_position` does in v4.6.0."""

    def fill(m: re.Match[str]) -> str:
        if position is not None:
            return str(position)
        return m.group(1) if m.group(1) is not None else "0"

    return VC_POSITION_RE.sub(fill, name)


def resolve_templates(templates: dict[str, str], position: int | None = None) -> dict[str, str]:
    return {resolve(name, position): type_ for name, type_ in templates.items()}


def member_templates(templates: dict[str, str], number: int) -> dict[str, str]:
    """A stack member's ports as NetBox has them once renumbered (D44): every
    three-number port starts with its switch number, whether the template says
    `{vc_position}` or `1`; the rest as NetBox fills them in."""
    result = {}
    for name, type_ in resolve_templates(templates, number).items():
        m = _PORT.match(name)
        result[f"{m.group(1)}{number}{m.group(3)}" if m else name] = type_
    return result


# -- members and the virtual chassis (D44, slice 2) ---------------------------
#
# The lowest-numbered switch is the device named by the hostname, sent by the
# devices slice. The others, `<hostname>:N`, go first in their own slice: a
# member renamed away from the hostname (switch 1 came back) must give the name
# up before the hostname device takes it, since Diode finds a device by name
# before serial (D18). Members join the chassis by its name only; the master is
# set through the NetBox API afterwards (see devices.stack_fields).


def others(inp: IngestInput) -> tuple[Any, ...]:
    """The members other than the one named by the hostname."""
    return inp.stack[1:]


def build_members(inp: IngestInput) -> list[Any]:
    df, facts = inp.device_file, inp.facts
    manufacturer = Manufacturer(name=facts.vendor)
    platform = Platform(
        name=devices.platform_name(inp),
        manufacturer=manufacturer,
        parent=Platform(name=devices.platform_family(inp), manufacturer=manufacturer),
    )
    entities = []
    for member in others(inp):
        t = inp.member_types.get(member.number)
        rack, position, face = df.placement(member.number)
        entities.append(
            Entity(
                device=Device(
                    name=inp.member_name(member),
                    serial=member.serial_number,
                    status=df.status.value,
                    site=Site(name=df.site),
                    rack=Rack(name=rack, site=Site(name=df.site)) if rack else None,
                    position=position,
                    face=face,
                    role=DeviceRole(name=df.role),
                    device_type=DeviceType(
                        model=t.model if t else None,
                        part_number=t.part_number if t else member.model,
                        manufacturer=manufacturer,
                    ),
                    platform=platform,
                    custom_fields={
                        CHASSIS_SERIAL_FIELD: CustomFieldValue(text=member.serial_number)
                    },
                    tags=[TAG],
                    **devices.stack_fields(inp, member),
                )
            )
        )
    return entities


def _master(inp: IngestInput) -> Any:
    return next((m for m in inp.stack if m.master), None)


def check_members(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The stack's members, its virtual chassis and their placement (D44)."""
    stack = inp.stack
    if not stack:
        return
    df, hostname = inp.device_file, inp.facts.hostname
    head = stack[0]
    numbers = {m.number for m in stack}
    if head.number != 1:
        report.warnings.append(
            f"switch 1 isn't in the stack: switch {head.number} takes the name {hostname!r} "
            "(D44); it's renamed back when switch 1 returns"
        )
    if head.number in df.stack:
        report.errors.append(
            f"stack switch {head.number} is the device {hostname!r}: give its rack and "
            "position at the top of the device file, not under `stack`"
        )
    for number in sorted(set(df.stack) - numbers):
        report.warnings.append(f"the device file places stack switch {number}, which isn't there")

    site = devices._existing(reader, Creatable.SITE, df.site)
    chassis = reader.virtual_chassis(hostname)
    in_chassis: list[DeviceRecord] = []
    if len(chassis) > 1:
        report.errors.append(
            f"NetBox has {len(chassis)} virtual chassis named {hostname!r}; delete the extra ones"
        )
    elif chassis:
        in_chassis = reader.devices(virtual_chassis_id=chassis[0].id)
    else:
        report.creates.append(f"virtual chassis {hostname!r} with {len(stack)} members (D44)")
    serials = {m.serial_number for m in stack}
    stale = [d for d in in_chassis if d.chassis_serial not in serials]
    if stale:
        report.warnings.append(
            f"{len(stale)} member(s) of virtual chassis {hostname!r} aren't in the stack any "
            "more, left as they are: " + ", ".join(devices._describe(d) for d in stale)
        )

    found = {m.number: reader.devices(chassis_serial=m.serial_number) for m in stack}
    stack_ids = {d.id for records in found.values() for d in records} | {d.id for d in in_chassis}
    for member in others(inp):
        name = inp.member_name(member)
        who = f"stack switch {member.number}: "
        t = inp.member_types.get(member.number)
        if t is None:
            report.errors.append(
                f"{who}device type {inp.facts.vendor} {member.model!r} isn't in NetBox (looked "
                "up by part number); ingest imports it (import-types on its own)"
            )
        existing = found[member.number]
        if len(existing) > 1:
            report.errors.append(
                f"{who}chassis serial {member.serial_number!r} matches several devices: "
                + ", ".join(devices._describe(d) for d in existing)
            )
            continue
        clash = [
            d
            for d in (reader.devices(name=name, site_id=site.id) if site is not None else [])
            if d.chassis_serial != member.serial_number and d.id not in stack_ids
        ]
        if clash:
            report.errors.append(
                f"{who}{devices._describe(clash[0])} already has the name {name!r}; rename or "
                "delete it in NetBox"
            )
        if existing:
            d = existing[0]
            changes = []
            if d.name != name:
                changes.append(f"rename from {d.name!r}")
            if d.site != df.site:
                changes.append(f"move from site {d.site!r}")
            report.updates.append(
                f"{who}{devices._describe(d)}" + (f": {', '.join(changes)}" if changes else "")
            )
        else:
            report.creates.append(
                f"{who}device {name!r} ({member.model}, chassis serial {member.serial_number!r})"
            )
            report.updates.append(
                f"{who}its ports are renumbered to {member.number}/x/x once it's created: Diode "
                "adds it to the chassis only afterwards (D44)"
            )
        _check_placement(inp, reader, site, member, t, stack_ids, report)
    _check_overlaps(inp, report)
    for line in _renumber_lines(renumbering(inp, reader)):
        report.updates.append(f"{line} through the NetBox API (D44)")

    master = _master(inp)
    if master is not None and chassis and len(chassis) == 1:
        want = inp.member_name(master)
        if chassis[0].master != want:
            report.updates.append(
                f"virtual chassis {hostname!r} master: {chassis[0].master or 'none'} -> {want} "
                "(through the NetBox API, D44)"
            )


#: A stack member's own port: three numbers, the first its switch number.
_PORT = re.compile(r"^(?!Ethernet\d)([A-Za-z-]+)(\d+)(/\d+/\d+)$")


def renumbering(inp: IngestInput, reader: NetBoxReader) -> dict[int, tuple[str, str, str]]:
    """Member ports NetBox named for another position: interface id -> (member's
    name, old name, new name) (D44).

    Diode creates a member outside its chassis and adds it afterwards, so NetBox
    names its ports from the template with the fallback 1. A standalone switch
    that joins a stack keeps its "1/..." names too.
    """
    result: dict[int, tuple[str, str, str]] = {}
    for member in inp.stack:
        found = reader.devices(chassis_serial=member.serial_number)
        if len(found) != 1:
            continue
        ports = reader.interfaces(found[0].id)
        names = {i.name for i in ports}
        for port in ports:
            m = _PORT.match(port.name)
            if m is None or int(m.group(2)) == member.number:
                continue
            new = f"{m.group(1)}{member.number}{m.group(3)}"
            if new not in names:
                result[port.id] = (inp.member_name(member), port.name, new)
    return result


def _renumber_lines(renames: dict[int, tuple[str, str, str]]) -> list[str]:
    by_device: dict[str, list[tuple[str, str]]] = {}
    for device, old, new in renames.values():
        by_device.setdefault(device, []).append((old, new))
    return [
        f"{device}: {len(pairs)} port(s) renumbered ({pairs[0][0]} -> {pairs[0][1]}, ...)"
        for device, pairs in sorted(by_device.items())
    ]


def renumber_ports(
    inp: IngestInput, reader: NetBoxReader, writer: Callable[[], StackWriter] | None
) -> list[str]:
    """Rename member ports to their switch's number; `writer` None is a dry run."""
    if not inp.stack:
        return []
    renames = renumbering(inp, reader)
    if not renames:
        return []
    lines = _renumber_lines(renames)
    if writer is None:
        return [f"would be: {line}" for line in lines]
    writer().rename_interfaces({i: new for i, (_, _, new) in renames.items()})
    return lines


def verify_renumbered(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    if not inp.stack:
        return []
    return [f"{d}: {old} still isn't {new}" for d, old, new in renumbering(inp, reader).values()]


def _check_placement(
    inp: IngestInput,
    reader: NetBoxReader,
    site: Any,
    member: Any,
    t: Any,
    stack_ids: set[int],
    report: CheckReport,
) -> None:
    df = inp.device_file
    rack, position, face = df.placement(member.number)
    if rack is None or site is None:
        return
    who = f"stack switch {member.number}: "
    if (
        devices._existing(reader, Creatable.RACK, rack, site.id) is None
        and Creatable.RACK not in df.create
    ):
        report.errors.append(
            f"{who}rack {rack!r} not found in site {df.site!r}; fix it, or add 'rack' to create"
        )
        return
    if position is not None:
        devices.check_space(
            reader, site.id, rack, position, face, devices.size_of_type(t), stack_ids, report, who
        )


def _check_overlaps(inp: IngestInput, report: CheckReport) -> None:
    """The stack's own members mustn't share units with each other."""
    df = inp.device_file
    placed: list[tuple[str, str, float, str | None, Any]] = []
    if df.rack and df.position is not None:
        size = devices.size_of_type(inp.device_type)
        placed.append((inp.member_name(inp.stack[0]), df.rack, df.position, df.face, size))
    for member in others(inp):
        rack, position, face = df.placement(member.number)
        if rack and position is not None:
            size = devices.size_of_type(inp.member_types.get(member.number))
            placed.append((inp.member_name(member), rack, position, face, size))
    for i, (name, rack, pos, face, size) in enumerate(placed):
        for name2, rack2, pos2, face2, size2 in placed[i + 1 :]:
            same_side = size.is_full_depth or size2.is_full_depth or face == face2
            overlaps = pos < pos2 + max(size2.u_height, 0.5) and pos2 < pos + max(
                size.u_height, 0.5
            )
            if rack == rack2 and same_side and overlaps:
                report.errors.append(
                    f"stack members {name!r} (U{pos:g}) and {name2!r} (U{pos2:g}) overlap in "
                    f"rack {rack!r}"
                )


def verify_members(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    from netboxsync.addresses import poll

    members = others(inp)
    if not members:
        return []

    def compare() -> list[str]:
        problems = []
        for member in members:
            found = reader.devices(chassis_serial=member.serial_number)
            name = inp.member_name(member)
            if len(found) != 1:
                problems.append(f"stack switch {member.number} ({name}) isn't in NetBox")
                continue
            d = found[0]
            want = {
                "name": name,
                "virtual_chassis": inp.facts.hostname,
                "vc_position": member.number,
            }
            problems += [
                f"stack switch {member.number} {key} is {getattr(d, key)!r}, expected {value!r}"
                for key, value in want.items()
                if getattr(d, key) != value
            ]
        return problems

    return poll(compare, timeout, interval, sleep, clock)


def set_master(
    inp: IngestInput, reader: NetBoxReader, writer: Callable[[], StackWriter] | None
) -> list[str]:
    """Make the SDK's master its chassis's master, if it isn't (D44); `writer`
    None is a dry run."""
    master = _master(inp)
    if not inp.stack or master is None:
        return []
    hostname, name = inp.facts.hostname, inp.member_name(master)
    chassis = reader.virtual_chassis(hostname)
    if writer is None and not chassis:
        return [f"would make {name} master of the new virtual chassis {hostname!r}"]
    if len(chassis) != 1:
        raise NetBoxError(f"virtual chassis {hostname!r}: found {len(chassis)}, expected 1")
    if chassis[0].master == name:
        return []
    if writer is None:
        return [f"would make {name} master of virtual chassis {hostname!r}"]
    found = reader.devices(chassis_serial=master.serial_number)
    if len(found) != 1:
        raise NetBoxError(
            f"stack master {name!r} (chassis serial {master.serial_number!r}) not found"
        )
    writer().set_master(chassis[0].id, found[0].id)
    return [f"made {name} master of virtual chassis {hostname!r}"]


def verify_master(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    master = _master(inp)
    if not inp.stack or master is None:
        return []
    chassis = reader.virtual_chassis(inp.facts.hostname)
    want = inp.member_name(master)
    if len(chassis) != 1 or chassis[0].master != want:
        return [f"virtual chassis {inp.facts.hostname!r} master isn't {want}"]
    return []


def nothing(inp: IngestInput) -> list[Any]:
    return []


def checked_with_members(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The master is checked with the members."""
