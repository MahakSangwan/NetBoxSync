"""Slice 4: VRFs, IP addresses and the primary IP (D6, D32).

Every address the device reports goes on its interface, through Diode. VRFs
are one per name, shared by every device (a VRF without an RD is matched by
name), and NX-OS's `default` VRF is NetBox's global table. IOS secondary
addresses get role `secondary`. IPv6 link-local addresses are left out: they
aren't routable, and a hand-set fe80::1 repeats on every interface.

Diode identifies an address by host address and VRF alone, so an address
another device already has would be moved off it. `check` makes that an
error for now; shared (anycast) addresses get their own write-token path
when the first one turns up (D32). No prefixes: those come from BlueCat later.

The primary IP is its own slice, sent after the addresses have been read
back: NetBox only takes a primary IP that's already on one of the device's
interfaces. Which interface (D6): the device file's `management_interface`,
else `mgmt0` if it has an address, else the check fails.
"""

import ipaddress
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxlabs.diode.sdk.ingester import VRF, Device, Entity, Interface, IPAddress, Site

from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, IPAddressRecord, NetBoxReader
from netboxsync.snapshot import GetterStatus

log = logging.getLogger(__name__)

#: The device's name for the global routing table.
GLOBAL_VRFS = frozenset({"default", "global"})
DEFAULT_MANAGEMENT_INTERFACE = "mgmt0"
SECONDARY = "secondary"


@dataclass(frozen=True)
class PlannedAddress:
    #: With its mask, e.g. "10.0.0.5/24".
    address: str
    interface: str
    #: None: the global table.
    vrf: str | None
    secondary: bool

    @property
    def host(self) -> str:
        return str(ipaddress.ip_interface(self.address).ip)

    @property
    def version(self) -> int:
        return ipaddress.ip_interface(self.address).version


def collected(inp: IngestInput) -> bool:
    return inp.snapshot.status("ip_addresses") is GetterStatus.OK


def vrf_name(vrf: str | None) -> str | None:
    return None if vrf is None or vrf.lower() in GLOBAL_VRFS else vrf


def plan(inp: IngestInput) -> list[PlannedAddress]:
    if not collected(inp):
        return []
    planned = []
    for a in inp.snapshot.get("ip_addresses"):
        if a.address.version == 6 and a.address.ip.is_link_local:
            continue
        planned.append(
            PlannedAddress(
                address=str(a.address),
                interface=a.interface,
                vrf=vrf_name(a.vrf),
                secondary=a.secondary,
            )
        )
    return planned


def _device(inp: IngestInput) -> Any:
    return Device(name=inp.facts.hostname, site=Site(name=inp.device_file.site))


def _ip(inp: IngestInput, a: PlannedAddress, *, tags: bool = True) -> Any:
    return IPAddress(
        address=a.address,
        vrf=VRF(name=a.vrf) if a.vrf else None,
        assigned_object_interface=Interface(name=a.interface, device=_device(inp)),
        role=SECONDARY if a.secondary else None,
        tags=[TAG] if tags else None,
    )


def build(inp: IngestInput) -> list[Any]:
    return [Entity(ip_address=_ip(inp, a)) for a in plan(inp)]


# -- checking --------------------------------------------------------------


def _where(r: IPAddressRecord) -> str:
    if r.device is None:
        return f"#{r.id} (not on a device interface)"
    return f"#{r.id} on {r.device} {r.interface}"


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    status = inp.snapshot.status("ip_addresses")
    if status is not GetterStatus.OK:
        report.warnings.append(
            f"IP addresses weren't collected ({status.value if status else 'missing'}); "
            "the IP address and primary IP slices are skipped"
        )
        return
    planned = plan(inp)
    _check_against_interfaces(inp, planned, report)

    seen = Counter((a.host, a.vrf) for a in planned)
    for (host, vrf), n in sorted(seen.items(), key=lambda x: (x[0][0], x[0][1] or "")):
        if n > 1:
            report.errors.append(
                f"address {host} ({vrf or 'global'}) is on {n} interfaces of this device; "
                "NetBox would keep only one"
            )

    device = reader.devices(chassis_serial=inp.facts.serial_number)
    device_id = device[0].id if len(device) == 1 else None
    hostname = inp.facts.hostname
    known: dict[str, list[IPAddressRecord]] = {}
    for r in reader.ip_addresses(addresses=[a.host for a in planned]) if planned else []:
        known.setdefault(str(ipaddress.ip_interface(r.address).ip), []).append(r)
    creates = updates = 0
    for a in planned:
        same = [r for r in known.get(a.host, []) if r.vrf == a.vrf]
        others = [r for r in same if r.device_id is not None and r.device_id != device_id]
        if others:
            report.errors.append(
                f"address {a.address} ({a.vrf or 'global'}) on {a.interface} is already "
                + ", ".join(_where(r) for r in others)
                + ": Diode would move it to this device. A shared (anycast) address needs the "
                "write-token path, not built yet; a reused name for a site-local VRF needs "
                "that VRF listed as site-local (D32)"
            )
        elif same:
            updates += 1
        else:
            creates += 1
    if creates:
        report.creates.append(f"{creates} IP address(es)")
    if updates:
        report.updates.append(f"{updates} IP address(es) already in NetBox")
    vrfs = sorted({a.vrf for a in planned if a.vrf})
    if vrfs:
        report.updates.append(f"VRFs (shared by name, created if missing): {', '.join(vrfs)}")

    if device_id is not None:
        wanted = {(a.host, a.vrf) for a in planned}
        stale = [
            r
            for r in reader.ip_addresses(device_id=device_id)
            if (str(ipaddress.ip_interface(r.address).ip), r.vrf) not in wanted
        ]
        if stale:
            report.warnings.append(
                f"{len(stale)} address(es) on {hostname} in NetBox aren't on the device any "
                "more and are left as they are (prune, D26): "
                + ", ".join(f"{r.address} {r.interface}" for r in stale[:10])
            )

    _check_primary(inp, planned, report)


def _check_against_interfaces(
    inp: IngestInput, planned: list[PlannedAddress], report: CheckReport
) -> None:
    if inp.snapshot.status("interfaces") is not GetterStatus.OK:
        return
    names = {i.name for i in inp.snapshot.get("interfaces")}
    unknown = sorted({a.interface for a in planned if a.interface not in names})
    if unknown:
        report.errors.append(
            "addresses on interfaces the device didn't list among its interfaces: "
            + ", ".join(unknown)
        )


# -- primary IP ------------------------------------------------------------


@dataclass(frozen=True)
class Primary:
    interface: str
    ip4: PlannedAddress | None
    ip6: PlannedAddress | None


def primary(inp: IngestInput) -> Primary | None:
    """The primary IPv4/IPv6 (D6); None when no interface qualifies."""
    planned = plan(inp)
    chosen = inp.device_file.management_interface
    if chosen is None:
        if not any(a.interface == DEFAULT_MANAGEMENT_INTERFACE for a in planned):
            return None
        chosen = DEFAULT_MANAGEMENT_INTERFACE
    on = [a for a in planned if a.interface == chosen and not a.secondary]
    ip4 = next((a for a in on if a.version == 4), None)
    ip6 = next((a for a in on if a.version == 6), None)
    if ip4 is None and ip6 is None:
        return None
    return Primary(chosen, ip4, ip6)


def _check_primary(inp: IngestInput, planned: list[PlannedAddress], report: CheckReport) -> None:
    p = primary(inp)
    if p is not None:
        chosen = ", ".join(a.address for a in (p.ip4, p.ip6) if a)
        report.updates.append(f"primary IP: {chosen} on {p.interface}")
        return
    configured = inp.device_file.management_interface
    with_addresses = sorted({a.interface for a in planned if not a.secondary})
    where = (
        f"management_interface {configured!r} has no address"
        if configured
        else f"no management_interface in the device file and {DEFAULT_MANAGEMENT_INTERFACE} "
        "has no address"
    )
    report.errors.append(
        f"no primary IP: {where}. Set management_interface to one of: "
        + (", ".join(with_addresses) or "(no interface has an address)")
    )


def build_primary(inp: IngestInput) -> list[Any]:
    if not collected(inp):
        return []
    p = primary(inp)
    if p is None:
        return []
    device = Device(
        name=inp.facts.hostname,
        site=Site(name=inp.device_file.site),
        primary_ip4=_ip(inp, p.ip4, tags=False) if p.ip4 else None,
        primary_ip6=_ip(inp, p.ip6, tags=False) if p.ip6 else None,
    )
    return [Entity(device=device)]


# -- verifying ---------------------------------------------------------------


def _poll(
    compare: Callable[[], list[str]],
    timeout: float,
    interval: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> list[str]:
    deadline = clock() + timeout
    while True:
        problems = compare()
        if not problems or clock() >= deadline:
            return problems
        log.debug("not applied yet: %d differences", len(problems))
        sleep(interval)


def verify(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    planned = plan(inp)
    if not planned:
        return []

    def compare() -> list[str]:
        device = reader.devices(chassis_serial=inp.facts.serial_number)
        if len(device) != 1:
            return [f"device with chassis serial {inp.facts.serial_number!r} not found"]
        have = {
            (str(ipaddress.ip_interface(r.address).ip), r.vrf): r
            for r in reader.ip_addresses(device_id=device[0].id)
        }
        problems = []
        for a in planned:
            r = have.get((a.host, a.vrf))
            if r is None:
                problems.append(f"address {a.address} ({a.vrf or 'global'}) isn't on the device")
                continue
            if r.address != a.address:
                problems.append(f"address {a.host} has mask {r.address}, expected {a.address}")
            if r.interface != a.interface:
                problems.append(f"address {a.address} is on {r.interface}, expected {a.interface}")
            if a.secondary and r.role != SECONDARY:
                problems.append(f"address {a.address} role is {r.role!r}, expected 'secondary'")
        return problems

    return _poll(compare, timeout, interval, sleep, clock)


def verify_primary(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    p = primary(inp) if collected(inp) else None
    if p is None:
        return []

    def compare() -> list[str]:
        device = reader.devices(chassis_serial=inp.facts.serial_number)
        if len(device) != 1:
            return [f"device with chassis serial {inp.facts.serial_number!r} not found"]
        problems = []
        for field, want in (("primary_ip4", p.ip4), ("primary_ip6", p.ip6)):
            have = getattr(device[0], field)
            if want is not None and have != want.address:
                problems.append(f"device {field} is {have!r}, expected {want.address!r}")
        return problems

    return _poll(compare, timeout, interval, sleep, clock)
