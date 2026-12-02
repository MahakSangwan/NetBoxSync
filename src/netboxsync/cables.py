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
Neighbours NetBox doesn't have get no cable yet (placeholders: D41 slice b).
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
    Device,
    Entity,
    GenericObject,
    Interface,
    Site,
)

from netboxsync import interfaces
from netboxsync.addresses import poll
from netboxsync.diode import TAG
from netboxsync.inputs import FarDevice, IngestInput
from netboxsync.netbox import (
    CheckReport,
    DeviceRecord,
    InterfaceRecord,
    NetBoxError,
    NetBoxReader,
)
from netboxsync.netbox_write import CableWriter
from netboxsync.settings import strip_domain
from netboxsync.snapshot import GetterStatus

ACTIVE = "active"
MAX_LISTED = 10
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


def clean_name(name: str | None) -> str:
    """A neighbour's name without anything in brackets (an NX-OS serial)."""
    return re.sub(r"\(.*?\)", "", name or "").strip()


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
    name: str
    port: str
    protocol: str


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
        found.append(Neighbour(local, name, port, with_port[0].protocol))
    return found, disagree, sorted(portless)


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


@dataclass
class CablePlan:
    links: list[Link] = field(default_factory=list)
    #: Already in NetBox as reported.
    agreeing: list[Link] = field(default_factory=list)
    removals: list[Removal] = field(default_factory=list)
    not_in_netbox: list[str] = field(default_factory=list)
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


def plan(inp: IngestInput) -> CablePlan:
    result = CablePlan()
    if inp.neighbours is None or inp.interface_view is None:
        return result
    found, result.disagree, result.portless = neighbours(inp)
    hostname = inp.facts.hostname
    ours = inp.interface_view.records
    wanted: list[tuple[Link, InterfaceRecord]] = []
    for n in found:
        matches = inp.neighbours.get(n.name, ())
        if not matches:
            result.not_in_netbox.append(f"{n.name} ({n.local})")
            continue
        if len(matches) > 1:
            names = ", ".join(repr(m.record.name) for m in matches)
            result.ambiguous.append(f"{n.local}: neighbour {n.name!r} matches devices {names}")
            continue
        far = matches[0]
        port = _find_port(far, n.port)
        if port is None:
            result.unknown_ports.append(f"{n.local}: {far.record.name} has no {n.port!r}")
            continue
        link = Link(n.local, far.record.name, far.record.site, port.name, n.protocol)
        wanted.append((link, port))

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
            far_port.cable_id is not None
            and far_port.cable_id not in removed
            and not _ends_at(far_port, hostname, link.local)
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


def far_names(inp: IngestInput) -> set[str]:
    """The neighbour names to look up in NetBox."""
    found, _, _ = neighbours(inp)
    return {n.name for n in found}


def resolve(inp: IngestInput, reader: NetBoxReader) -> dict[str, tuple[FarDevice, ...]]:
    """NetBox's devices for each neighbour name, with their interfaces."""
    result: dict[str, tuple[FarDevice, ...]] = {}
    for name in sorted(far_names(inp)):
        seen: dict[int, DeviceRecord] = {}
        for prefix in _dotted_prefixes(name):
            seen.update((d.id, d) for d in reader.devices(name=prefix))
        seen.update((d.id, d) for d in reader.devices(name_prefix=name + "."))
        short = strip_domain(name, inp.domains)
        if short != name:
            seen.update((d.id, d) for d in reader.devices(name_prefix=short + "."))
        records = match(name, list(seen.values()), inp.domains)
        result[name] = tuple(
            FarDevice(d, {i.name: i for i in reader.interfaces(d.id)}) for d in records
        )
    return result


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
    if p.not_in_netbox:
        report.warnings.append(
            f"{len(p.not_in_netbox)} neighbour(s) aren't in NetBox, so no cable yet "
            f"(placeholders come with D41 slice b): {_listed(p.not_in_netbox)}"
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
    me = Device(name=inp.facts.hostname, site=Site(name=df.site))

    def end(device: Any, port: str) -> Any:
        return GenericObject(object_interface=Interface(name=port, device=device))

    return [
        Entity(
            cable=Cable(
                a_terminations=[end(me, link.local)],
                b_terminations=[
                    end(Device(name=link.device, site=Site(name=link.site)), link.port)
                ],
                status=ACTIVE,
                tags=[TAG],
            )
        )
        for link in plan(inp).links
    ]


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
        found = reader.devices(chassis_serial=inp.facts.serial_number)
        if len(found) != 1:
            raise NetBoxError(f"device with chassis serial {inp.facts.serial_number!r} not found")
        have = {i.name: i for i in reader.interfaces(found[0].id)}
        return [
            f"{link.local} has no cable to {link.device} {link.port}"
            for link in links
            if not _ends_at(have.get(link.local), link.device, link.port)
        ]

    return poll(compare, timeout, interval, sleep, clock)
