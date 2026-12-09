"""Cables from CDP/LLDP neighbours (D41).

Each local port the interfaces slice sends, with a neighbour, gets a cable
to that neighbour's port, if NetBox has the neighbour. CDP and LLDP for one
port are merged, CDP winning; neighbours that disagree give no cable. A
neighbour's name, without anything in brackets, is matched against NetBox's
device names whole or up to a dot (`match`), ignoring case: a hostname may
have dots itself, so the domain can't be cut off. Its port is matched against
that device's interfaces, as reported or with a Cisco abbreviation expanded.

Diode matches a cable by its exact ends, so one NetBox already has (traced
through patch panels) is left alone. CDP/LLDP wins: a different cable on
either end is deleted first, with the write token (Diode can't delete).

A neighbour NetBox doesn't have becomes a placeholder device (status
planned, description "placeholder: ..."), unless it's another device of this
run: its own ingest makes the cable. A placeholder's type is NetBox's for the
part number in its CDP platform, imported like any other, else a generic
`Placeholder` type; its role comes from its capabilities. Ports its type
doesn't have are created as `other`. A device being onboarded that has a
placeholder of its own type takes it over, cables and all (D41 b2).
"""

import ipaddress
import re
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from netboxlabs.diode.sdk.ingester import (
    Cable,
    CustomFieldValue,
    Device,
    DeviceRole,
    DeviceType,
    Entity,
    GenericObject,
    Interface,
    Manufacturer,
    Site,
)

from netboxsync import interfaces, stacks
from netboxsync.addresses import poll
from netboxsync.diode import TAG
from netboxsync.inputs import FarDevice, IngestInput, device_interfaces
from netboxsync.netbox import (
    CHASSIS_SERIAL_FIELD,
    CheckReport,
    DeviceRecord,
    DeviceTypeRecord,
    InterfaceRecord,
    NetBoxError,
    NetBoxReader,
)
from netboxsync.netbox_write import CableWriter, PlaceholderWriter
from netboxsync.settings import strip_domain
from netboxsync.snapshot import GetterStatus, Snapshot

#: NetBox 4.6 `LinkStatusChoices`: connected, planned, decommissioning. The docs call
#: it "Active", but the value is "connected" (dcim/choices.py).
CONNECTED = "connected"
PLANNED = "planned"
#: How a placeholder is told from a device (D41), with status planned.
PLACEHOLDER_PREFIX = "placeholder:"
#: The type of a placeholder whose model NetBox and the library don't have.
GENERIC_MODEL = "Placeholder"
CISCO, UNKNOWN = "Cisco", "Unknown"
OTHER = "other"
MAX_LISTED = 10
_MAC = re.compile(
    r"^([0-9a-f]{4}\.){2}[0-9a-f]{4}$|^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.IGNORECASE
)
_SERIAL = re.compile(r"\(([A-Za-z0-9]+)\)")
#: Cisco abbreviations, lower case, to the full name's start (D41).
_ABBREVIATIONS = {
    "fa": "FastEthernet",
    "gi": "GigabitEthernet",
    "tw": "TwoGigabitEthernet",
    "fi": "FiveGigabitEthernet",
    "te": "TenGigabitEthernet",
    "twe": "TwentyFiveGigE",
    "fo": "FortyGigabitEthernet",
    "hu": "HundredGigE",
    "eth": "Ethernet",
    "et": "Ethernet",
    "po": "Port-channel",
}
_ABBREVIATED = re.compile(r"^([A-Za-z]+)(\d.*)$")


#: What devices print for a name they don't have: NX-OS JSON says "null".
_NO_NAME = {"null", "none"}


def clean_name(name: str | None) -> str:
    """A neighbour's name without anything in brackets (an NX-OS serial).

    Empty when there's no name: also NX-OS's literal "null".
    """
    cleaned = re.sub(r"\(.*?\)", "", name or "").strip()
    return "" if cleaned.lower() in _NO_NAME else cleaned


def _dotted_prefixes(name: str) -> list[str]:
    """ "SW-1.1-NEW.company.com" -> SW-1, SW-1.1-NEW, SW-1.1-NEW.company, and itself."""
    try:
        ipaddress.ip_address(name)
        return [name]
    except ValueError:
        pass
    parts = name.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts))]


def match(
    name: str, devices: list[DeviceRecord], domains: tuple[str, ...] = ()
) -> list[DeviceRecord]:
    """The NetBox devices a neighbour's (clean) name may be (D41, D42).

    A domain can't be told from a dotted hostname ("SW-1.1-NEW.company.com")
    unless the settings list it. In order: the same name; the same name once
    a listed domain is stripped from both; NetBox names that start with the
    neighbour's and a dot (NetBox has the FQDN, the neighbour said less); the
    longest NetBox name that, with a dot, starts the neighbour's (the
    neighbour sent its FQDN).
    """
    key = name.lower()
    exact = [d for d in devices if d.name.lower() == key]
    if exact:
        return exact
    if domains:
        short = strip_domain(key, domains)
        same = [d for d in devices if strip_domain(d.name.lower(), domains) == short]
        if same:
            return same
    longer = [d for d in devices if d.name.lower().startswith(key + ".")]
    if longer:
        return longer
    shorter = [d for d in devices if key.startswith(d.name.lower() + ".")]
    if not shorter:
        return []
    longest = max(len(d.name) for d in shorter)
    return [d for d in shorter if len(d.name) == longest]


def expand(port: str) -> str:
    """ "Gi1/0/1" -> "GigabitEthernet1/0/1"; anything else as it is."""
    m = _ABBREVIATED.match(port)
    if m is None:
        return port
    full = _ABBREVIATIONS.get(m.group(1).lower())
    return f"{full}{m.group(2)}" if full else port


def _find_port(far: FarDevice, port: str) -> InterfaceRecord | None:
    by_name = {name.lower(): record for name, record in far.interfaces.items()}
    for candidate in (port, expand(port)):
        if (found := by_name.get(candidate.lower())) is not None:
            return found
    return None


@dataclass(frozen=True)
class Neighbour:
    """What one local port reports, merged over CDP and LLDP."""

    local: str
    #: Its clean name, lower case: the key to NetBox's devices.
    name: str
    port: str
    protocol: str
    #: Its clean name as reported.
    display: str = ""
    #: CDP platform, e.g. "cisco WS-C3850-24T".
    platform: str | None = None
    capabilities: tuple[str, ...] = ()
    #: The serial an NX-OS neighbour puts in brackets after its name.
    serial: str | None = None
    #: LLDP's port description.
    port_description: str | None = None


def neighbours(inp: IngestInput) -> tuple[list[Neighbour], list[str], list[str]]:
    """The neighbour per local port; and the ports that disagree, and those with no port."""
    if inp.snapshot.status("neighbors") is not GetterStatus.OK:
        return [], [], []
    sent = {p.name for p in interfaces.plan(inp)}
    seen: dict[str, list[Any]] = defaultdict(list)
    found: list[Neighbour] = []
    disagree: list[str] = []
    portless: list[str] = []
    for n in inp.snapshot.get("neighbors"):
        if n.local_interface not in sent:
            continue
        if clean_name(n.remote_name):
            seen[n.local_interface].append(n)
        else:
            portless.append(f"{n.local_interface} (no name: {n.remote_name!r})")
    for local, records in sorted(seen.items()):
        cdp = [r for r in records if r.protocol == "cdp"]
        chosen = cdp or records
        with_port = [r for r in chosen if r.remote_port]
        if not with_port:
            portless.append(f"{local} ({chosen[0].remote_name})")
            continue
        ends = {(clean_name(r.remote_name).lower(), r.remote_port) for r in with_port}
        if len(ends) > 1:
            listed = ", ".join(f"{n} {p}" for n, p in sorted(ends))
            disagree.append(f"{local}: {listed}")
            continue
        (name, port) = ends.pop()
        first = with_port[0]
        serial = _SERIAL.search(first.remote_name or "")
        found.append(
            Neighbour(
                local,
                name,
                port,
                first.protocol,
                display=clean_name(first.remote_name),
                platform=next((r.remote_platform for r in cdp if r.remote_platform), None),
                capabilities=capabilities(tuple(c for r in records for c in r.capabilities)),
                serial=serial.group(1) if serial else None,
                port_description=next(
                    (r.remote_port_description for r in records if r.remote_port_description),
                    None,
                ),
            )
        )
    return found, disagree, sorted(portless)


def part_number(platform: str | None) -> str | None:
    """The part number in a CDP platform: "cisco WS-C3850-24T" -> "WS-C3850-24T".

    None when what's left has spaces ("Cisco IP Phone 8845"): not a part number.
    """
    if not platform:
        return None
    text = platform.strip()
    if text.lower().startswith("cisco "):
        text = text[len("cisco ") :].strip()
    return text if text and " " not in text else None


def neighbour_models(snapshot: Snapshot) -> set[str]:
    """Part numbers in a snapshot's CDP neighbours, for the type import (D41)."""
    if snapshot.status("neighbors") is not GetterStatus.OK:
        return set()
    return {
        part
        for n in snapshot.get("neighbors")
        if n.protocol == "cdp" and (part := part_number(n.remote_platform))
    }


#: The LLDP capability legend (IOS and NX-OS print the same one).
_LLDP_CODES = {
    "r": "router",
    "b": "bridge",
    "t": "telephone",
    "c": "docsis-cable-device",
    "w": "wlan-access-point",
    "p": "repeater",
    "s": "station",
    "o": "other",
}
_CODE_RUN = re.compile(r"^[rbtcwpso]{2,}$")


def capabilities(raw: tuple[str, ...]) -> tuple[str, ...]:
    """Capabilities, with LLDP codes printed together split up: "br" -> bridge, router.

    netsdk 0.1.0 splits LLDP codes only at commas, so a device printing "BR"
    gives one unknown "br" (and netsdk warns about it). No capability word is
    made only of code letters, so a run of them can only be codes.
    """
    found: list[str] = []
    for cap in raw:
        if _CODE_RUN.match(cap.lower()):
            found.extend(_LLDP_CODES[c] for c in cap.lower())
        else:
            found.append(cap)
    return tuple(sorted(set(found)))


def role_of(capabilities: tuple[str, ...]) -> str:
    """A placeholder's role from what it advertises (D41)."""
    caps = " ".join(capabilities).lower()
    if "phone" in caps:
        return "phone"
    if "wlan" in caps or "access point" in caps or "trans-bridge" in caps:
        return "access-point"
    if "switch" in caps or "bridge" in caps:
        return "switch"
    if "router" in caps:
        return "router"
    if "host" in caps or "station" in caps:
        return "server"
    return "unknown"


def is_placeholder(device: DeviceRecord) -> bool:
    return device.status == PLANNED and device.description.startswith(PLACEHOLDER_PREFIX)


def same_name(a: str, b: str, domains: tuple[str, ...]) -> bool:
    """Two hostnames that may be one device: whole, without a listed domain, or up to a dot."""
    a, b = a.lower(), b.lower()
    return (
        a == b
        or strip_domain(a, domains) == strip_domain(b, domains)
        or a.startswith(b + ".")
        or b.startswith(a + ".")
    )


@dataclass(frozen=True)
class Link:
    """A cable to send: our port to a NetBox device's port."""

    local: str
    device: str
    site: str | None
    port: str
    protocol: str

    def __str__(self) -> str:
        return f"{self.local} <-> {self.device} {self.port}"


@dataclass(frozen=True)
class Removal:
    cable_id: int
    why: str


@dataclass(frozen=True)
class Placeholder:
    """A device NetBox doesn't have, seen as a neighbour (D41)."""

    name: str
    site: str
    manufacturer: str
    model: str
    role: str
    description: str
    chassis_serial: str
    #: False: the generic type, the model wasn't found.
    typed: bool


@dataclass(frozen=True)
class PlaceholderPort:
    device: str
    site: str | None
    name: str


@dataclass
class CablePlan:
    links: list[Link] = field(default_factory=list)
    placeholders: list[Placeholder] = field(default_factory=list)
    #: Ports to create on placeholders, new ones or ones NetBox has.
    placeholder_ports: list[PlaceholderPort] = field(default_factory=list)
    #: Neighbours that are other devices of this run.
    in_run: list[str] = field(default_factory=list)
    #: Already in NetBox as reported.
    agreeing: list[Link] = field(default_factory=list)
    removals: list[Removal] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    unknown_ports: list[str] = field(default_factory=list)
    disagree: list[str] = field(default_factory=list)
    portless: list[str] = field(default_factory=list)


def _ends_at(record: InterfaceRecord | None, device: str, port: str) -> bool:
    want = (device.lower(), port.lower())
    return record is not None and any(
        end is not None and (end[0].lower(), end[1].lower()) == want
        for end in (record.link_peer, record.connected)
    )


def _placeholder_port(n: Neighbour) -> str:
    """A placeholder's port: CDP's, expanded; an LLDP MAC address gives way to the port
    description."""
    if n.protocol == "lldp" and _MAC.match(n.port):
        return n.port_description or n.port
    return expand(n.port)


def _placeholder(inp: IngestInput, n: Neighbour) -> Placeholder:
    name = strip_domain(n.display, inp.domains)
    part = part_number(n.platform)
    found = inp.neighbour_types.get(part) if part else None
    manufacturer = CISCO if n.protocol == "cdp" else UNKNOWN
    return Placeholder(
        name=name,
        site=inp.device_file.site,
        manufacturer=found[0].manufacturer or manufacturer if found else manufacturer,
        model=found[0].model if found else GENERIC_MODEL,
        role=role_of(n.capabilities),
        description=(
            f"{PLACEHOLDER_PREFIX} seen by {inp.facts.hostname} {n.local} via {n.protocol.upper()}"
        ),
        chassis_serial=n.serial or f"{PLACEHOLDER_PREFIX}{name}",
        typed=found is not None,
    )


def plan(inp: IngestInput) -> CablePlan:
    result = CablePlan()
    if inp.neighbours is None or inp.interface_view is None:
        return result
    found, result.disagree, result.portless = neighbours(inp)
    ours = inp.interface_view.records
    wanted: list[tuple[Link, InterfaceRecord | None]] = []
    new: dict[str, Placeholder] = {}
    ports: dict[tuple[str, str], PlaceholderPort] = {}
    for n in found:
        matches = inp.neighbours.get(n.name, ())
        if len(matches) > 1:
            names = ", ".join(repr(m.record.name) for m in matches)
            result.ambiguous.append(f"{n.local}: neighbour {n.name!r} matches devices {names}")
            continue
        if matches:
            far = matches[0]
            port = _find_port(far, n.port)
            if port is not None:
                # A stack's port is on the member that has it (D44).
                holder = far.owner(port.name)
                link = Link(n.local, holder.name, holder.site, port.name, n.protocol)
                wanted.append((link, port))
            elif is_placeholder(far.record):
                name = _placeholder_port(n)
                pp = PlaceholderPort(far.record.name, far.record.site, name)
                ports.setdefault((pp.device.lower(), name.lower()), pp)
                wanted.append((Link(n.local, pp.device, pp.site, name, n.protocol), None))
            else:
                result.unknown_ports.append(f"{n.local}: {far.record.name} has no {n.port!r}")
            continue
        if any(same_name(n.display, other, inp.domains) for other in inp.in_run):
            result.in_run.append(f"{n.display} ({n.local})")
            continue
        ph = new.setdefault(strip_domain(n.display, inp.domains).lower(), _placeholder(inp, n))
        name = _placeholder_port(n)
        templates = inp.neighbour_types.get(part_number(n.platform) or "", (None, frozenset()))[1]
        if ph.typed and name in templates:
            pass  # NetBox creates it with the device
        else:
            pp = PlaceholderPort(ph.name, ph.site, name)
            ports.setdefault((pp.device.lower(), name.lower()), pp)
        wanted.append((Link(n.local, ph.name, ph.site, name, n.protocol), None))
    result.placeholders = sorted(new.values(), key=lambda p: p.name.lower())
    result.placeholder_ports = sorted(ports.values(), key=lambda p: (p.device.lower(), p.name))

    # Two of our ports can't both be cabled to one far port.
    claims: dict[tuple[str, str], list[Link]] = defaultdict(list)
    for link, _ in wanted:
        claims[(link.device.lower(), link.port.lower())].append(link)
    removed: set[int] = set()
    for link, far_port in wanted:
        rivals = claims[(link.device.lower(), link.port.lower())]
        if len(rivals) > 1:
            result.disagree.append(
                f"{link.device} {link.port} is the neighbour of "
                + ", ".join(r.local for r in rivals)
            )
            continue
        mine = ours.get(link.local)
        if _ends_at(mine, link.device, link.port):
            result.agreeing.append(link)
            continue
        why = f"{link.protocol.upper()} says {link}"
        if mine is not None and mine.cable_id is not None and mine.cable_id not in removed:
            removed.add(mine.cable_id)
            end = mine.link_peer or mine.connected
            to = f"{end[0]} {end[1]}" if end else "something else"
            result.removals.append(
                Removal(mine.cable_id, f"cable #{mine.cable_id} {link.local} <-> {to}: {why}")
            )
        if (
            far_port is not None
            and far_port.cable_id is not None
            and far_port.cable_id not in removed
            and not _ends_at(far_port, inp.device_for(link.local), link.local)
        ):
            removed.add(far_port.cable_id)
            end = far_port.link_peer or far_port.connected
            to = f"{end[0]} {end[1]}" if end else "something else"
            result.removals.append(
                Removal(
                    far_port.cable_id,
                    f"cable #{far_port.cable_id} {link.device} {link.port} <-> {to}: {why}",
                )
            )
        result.links.append(link)
    result.disagree.sort()
    return result


def _far_device(device: DeviceRecord, reader: NetBoxReader) -> FarDevice:
    """A neighbour's NetBox device with its ports; a stack's span its members (D44).

    Other switches see a stack under its hostname, with ports like Gi2/0/48 that
    are on member `<hostname>:2`. Where two members have a port of the same name
    (each switch's management port), the device's own is kept.
    """
    interfaces = {i.name: i for i in reader.interfaces(device.id)}
    owners: dict[str, DeviceRecord] = {}
    chassis = reader.virtual_chassis(device.virtual_chassis) if device.virtual_chassis else []
    if len(chassis) == 1:
        for member in reader.devices(virtual_chassis_id=chassis[0].id):
            if member.id == device.id:
                continue
            for i in reader.interfaces(member.id):
                if i.name not in interfaces:
                    interfaces[i.name] = i
                    owners[i.name] = member
    return FarDevice(device, interfaces, owners)


def lookup(name: str, reader: NetBoxReader, domains: tuple[str, ...]) -> list[DeviceRecord]:
    """The NetBox devices a hostname may be (`match`), in any site."""
    return match(name.lower(), candidates(name, reader, domains), domains)


def candidates(name: str, reader: NetBoxReader, domains: tuple[str, ...]) -> list[DeviceRecord]:
    """Every NetBox device whose name may be this hostname's, before `match` picks."""
    key = name.lower()
    seen: dict[int, DeviceRecord] = {}
    for prefix in _dotted_prefixes(key):
        seen.update((d.id, d) for d in reader.devices(name=prefix))
    seen.update((d.id, d) for d in reader.devices(name_prefix=key + "."))
    short = strip_domain(key, domains)
    if short != key:
        seen.update((d.id, d) for d in reader.devices(name=short))
        seen.update((d.id, d) for d in reader.devices(name_prefix=short + "."))
    return list(seen.values())


def resolve(
    inp: IngestInput, reader: NetBoxReader
) -> tuple[dict[str, tuple[FarDevice, ...]], dict[str, tuple[DeviceTypeRecord, frozenset[str]]]]:
    """NetBox's devices for each neighbour name, with their interfaces; and the
    types placeholders would get, by part number."""
    devices: dict[str, tuple[FarDevice, ...]] = {}
    types: dict[str, tuple[DeviceTypeRecord, frozenset[str]]] = {}
    found, _, _ = neighbours(inp)
    for n in sorted(found, key=lambda n: n.name):
        if n.name in devices:
            continue
        # An advertised serial is the surest key (D18), then the name.
        records = reader.devices(chassis_serial=n.serial) if n.serial else []
        if len(records) != 1:
            records = lookup(n.name, reader, inp.domains)
        devices[n.name] = tuple(_far_device(d, reader) for d in records)
        part = part_number(n.platform)
        if not records and part and part not in types:
            typed = [
                t
                for t in reader.device_types(part_number=part)
                if t.manufacturer == CISCO and t.part_number == part
            ]
            if len(typed) == 1:
                names = stacks.resolve_templates(reader.interface_templates(typed[0].id))
                types[part] = (typed[0], frozenset(names))
    return devices, types


# -- checking ------------------------------------------------------------------


def _listed(items: list[Any]) -> str:
    shown = "; ".join(str(i) for i in items[:MAX_LISTED])
    return shown + (f"; ... and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else "")


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    status = inp.snapshot.status("neighbors")
    if status is not GetterStatus.OK:
        report.warnings.append(
            f"neighbours weren't collected ({status.value if status else 'missing'}); "
            "the cable slices are skipped"
        )
        return
    p = plan(inp)
    for item in p.ambiguous:
        report.errors.append(f"{item}: can't tell which, so no cable (D41)")
    if p.links:
        report.creates.append(f"{len(p.links)} cable(s): {_listed(p.links)}")
    if p.agreeing:
        report.updates.append(f"{len(p.agreeing)} cable(s) already in NetBox, left as they are")
    if p.removals:
        report.warnings.append(
            f"{len(p.removals)} cable(s) deleted with the write token, CDP/LLDP wins (D41): "
            + _listed([r.why for r in p.removals])
        )
    if p.placeholders:
        report.creates.append(
            f"{len(p.placeholders)} placeholder device(s) (D41): "
            + _listed([f"{ph.name} ({ph.role}, {ph.model})" for ph in p.placeholders])
        )
        generic = [ph.name for ph in p.placeholders if not ph.typed]
        if generic:
            report.warnings.append(
                f"{len(generic)} placeholder(s) get the generic type {GENERIC_MODEL!r}: their "
                "model isn't in NetBox or the library, or wasn't advertised; onboarding one "
                f"later means deleting it first (D29): {_listed(generic)}"
            )
    if p.placeholder_ports:
        report.creates.append(
            f"{len(p.placeholder_ports)} placeholder port(s) as {OTHER!r}: "
            + _listed([f"{pp.device} {pp.name}" for pp in p.placeholder_ports])
        )
    if p.in_run:
        report.updates.append(
            f"{len(p.in_run)} neighbour(s) are devices of this run, so no placeholder; "
            f"their own ingest makes the cable: {_listed(p.in_run)}"
        )
    if p.unknown_ports:
        report.warnings.append(
            f"{len(p.unknown_ports)} neighbour port(s) aren't in NetBox, so no cable: "
            + _listed(p.unknown_ports)
        )
    if p.disagree:
        report.warnings.append(
            f"{len(p.disagree)} port(s) with neighbours that disagree, so no cable: "
            + _listed(p.disagree)
        )
    if p.portless:
        report.warnings.append(
            f"{len(p.portless)} neighbour(s) didn't say their name or port, so no cable: "
            + _listed(p.portless)
        )


def checked_with_cables(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The stale cables are checked with the cables (one plan)."""


def own_placeholders(inp: IngestInput, reader: NetBoxReader) -> tuple[DeviceRecord, ...]:
    """Placeholders for this very device: by name, or by an advertised serial (D41 b2)."""
    hostname, serial = inp.facts.hostname, inp.serial
    found = {
        d.id: d
        for d in candidates(hostname, reader, inp.domains)
        if is_placeholder(d) and same_name(hostname, d.name, inp.domains)
    }
    found.update((d.id, d) for d in reader.devices(chassis_serial=serial) if is_placeholder(d))
    return tuple(sorted(found.values(), key=lambda d: d.id))


def _type_name(d: DeviceRecord) -> str:
    return repr(d.device_type) if d.device_type else "no type"


def check_adoption(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """Which placeholder this device takes over, and which it replaces (D41 b2)."""
    if not inp.placeholders:
        return
    if inp.device_type is None and not inp.device_exists:
        return  # the device check reports the missing type; nothing's decided yet
    for ph in inp.discarded:
        if inp.device_exists:
            why = "NetBox has the device itself"
        elif inp.device_type is not None and ph.device_type_id != inp.device_type.id:
            why = (
                f"its type is {_type_name(ph)}, this device's {inp.device_type.model!r}, and "
                "NetBox wouldn't create the device's interfaces on a type change (D29)"
            )
        else:
            why = "another placeholder of this device is adopted"
        report.warnings.append(
            f"placeholder #{ph.id} {ph.name!r} in site {ph.site!r} is deleted with the write "
            f"token and replaced: {why}. Its cables come back from this device's neighbours "
            "now, and from the others' as they're ingested (D41)"
        )
    adopted = inp.adopting
    if adopted is None:
        return
    ph = adopted
    changes = []
    if ph.name != inp.facts.hostname:
        changes.append(f"renamed to {inp.facts.hostname!r}")
    if ph.site != inp.device_file.site:
        changes.append(f"moved to site {inp.device_file.site!r}")
    report.updates.append(
        f"adopting placeholder #{ph.id} {ph.name!r} in site {ph.site!r}"
        + (f": {', '.join(changes)}" if changes else "")
        + "; its cables are kept (D41)"
    )


def checked_with_adoption(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The placeholders replaced are checked with the adoption."""


def delete_placeholders(
    inp: IngestInput, reader: NetBoxReader, writer: Callable[[], PlaceholderWriter] | None
) -> list[str]:
    """Delete this device's placeholders it doesn't adopt; `writer` None is a dry run."""
    gone = inp.discarded
    if not gone:
        return []
    client = writer() if writer is not None else None
    done = []
    for ph in gone:
        what = f"placeholder #{ph.id} {ph.name!r} in site {ph.site!r}"
        if client is not None:
            # Its cables first: deleting the device left them holding the far
            # ports, and NetBox then refused a new cable there (found live).
            cable_ids = {i.cable_id for i in reader.interfaces(ph.id) if i.cable_id}
            for cable_id in sorted(cable_ids):
                client.delete_cable(cable_id)
            client.delete_device(ph.id)
            done.append(
                f"deleted {what}" + (f" and its {len(cable_ids)} cable(s)" if cable_ids else "")
            )
        else:
            done.append(f"would delete {what}")
    return done


def build_adoption(inp: IngestInput) -> list[Any]:
    ph = inp.adopting
    if ph is None:
        return []
    return [
        Entity(
            device=Device(
                name=ph.name,
                site=Site(name=ph.site),
                # Sent empty to clear it: no longer a placeholder.
                description="",
                custom_fields={CHASSIS_SERIAL_FIELD: CustomFieldValue(text=inp.serial)},
            )
        )
    ]


def verify_adoption(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    ph = inp.adopting
    if ph is None:
        return []
    serial = inp.serial

    def compare() -> list[str]:
        found = reader.devices(chassis_serial=serial)
        if [d.id for d in found] != [ph.id]:
            return [f"placeholder #{ph.id} {ph.name!r} doesn't have chassis serial {serial!r}"]
        if found[0].description:
            return [f"placeholder #{ph.id} {ph.name!r} still has its description"]
        return []

    return poll(compare, timeout, interval, sleep, clock)


# -- writing -------------------------------------------------------------------


def nothing(inp: IngestInput) -> list[Any]:
    return []


def remove_stale(
    inp: IngestInput, reader: NetBoxReader, writer: Callable[[], CableWriter] | None
) -> list[str]:
    """Delete the cables CDP/LLDP contradicts; `writer` None is a dry run."""
    removals = plan(inp).removals
    if not removals:
        return []
    client = writer() if writer is not None else None
    done = []
    for r in removals:
        if client is not None:
            client.delete_cable(r.cable_id)
            done.append(f"deleted {r.why}")
        else:
            done.append(f"would delete {r.why}")
    return done


def verify_removed(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    """The API deleted them, or said why not; nothing to read back."""
    return []


def build(inp: IngestInput) -> list[Any]:
    df = inp.device_file

    def me(port: str) -> Any:
        return Device(name=inp.device_for(port), site=Site(name=df.site))  # its member's (D44)

    def end(device: Any, port: str) -> Any:
        return GenericObject(object_interface=Interface(name=port, device=device))

    return [
        Entity(
            cable=Cable(
                a_terminations=[end(me(link.local), link.local)],
                b_terminations=[
                    end(Device(name=link.device, site=Site(name=link.site)), link.port)
                ],
                status=CONNECTED,
                tags=[TAG],
            )
        )
        for link in plan(inp).links
    ]


def build_placeholders(inp: IngestInput) -> list[Any]:
    return [
        Entity(
            device=Device(
                name=ph.name,
                site=Site(name=ph.site),
                role=DeviceRole(name=ph.role),
                device_type=DeviceType(
                    model=ph.model, manufacturer=Manufacturer(name=ph.manufacturer)
                ),
                status=PLANNED,
                description=ph.description,
                custom_fields={CHASSIS_SERIAL_FIELD: CustomFieldValue(text=ph.chassis_serial)},
                tags=[TAG],
            )
        )
        for ph in plan(inp).placeholders
    ]


def build_placeholder_ports(inp: IngestInput) -> list[Any]:
    return [
        Entity(
            interface=Interface(
                name=pp.name,
                device=Device(name=pp.device, site=Site(name=pp.site)),
                type=OTHER,
                tags=[TAG],
            )
        )
        for pp in plan(inp).placeholder_ports
    ]


def _placeholder_ids(names: list[str], reader: NetBoxReader) -> dict[str, int | None]:
    found: dict[str, int | None] = {}
    for name in names:
        records = [d for d in reader.devices(name=name) if d.name.lower() == name.lower()]
        found[name] = records[0].id if len(records) == 1 else None
    return found


def verify_placeholders(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    placeholders = plan(inp).placeholders
    if not placeholders:
        return []

    def compare() -> list[str]:
        ids = _placeholder_ids([ph.name for ph in placeholders], reader)
        return [f"placeholder {name!r} isn't in NetBox" for name, i in ids.items() if i is None]

    return poll(compare, timeout, interval, sleep, clock)


def verify_placeholder_ports(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    ports = plan(inp).placeholder_ports
    if not ports:
        return []

    def compare() -> list[str]:
        ids = _placeholder_ids(sorted({pp.device for pp in ports}), reader)
        have: dict[str, set[str]] = {
            name: {i.name for i in reader.interfaces(i_d)} if i_d is not None else set()
            for name, i_d in ids.items()
        }
        return [
            f"placeholder {pp.device!r} has no port {pp.name!r}"
            for pp in ports
            if pp.name not in have[pp.device]
        ]

    return poll(compare, timeout, interval, sleep, clock)


def verify(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Each cable sent leads from our port to the neighbour's."""
    links = plan(inp).links
    if not links:
        return []

    def compare() -> list[str]:
        found = device_interfaces(inp, reader)
        if found is None:
            raise NetBoxError(f"device with chassis serial {inp.serial!r} not found")
        have = {i.name: i for i in found}
        return [
            f"{link.local} has no cable to {link.device} {link.port}"
            for link in links
            if not _ends_at(have.get(link.local), link.device, link.port)
        ]

    return poll(compare, timeout, interval, sleep, clock)
