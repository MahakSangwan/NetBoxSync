"""Slice 4: VRFs, IP addresses and the primary IP (D6, D32).

Every address the device reports goes on its interface, through Diode. VRFs
are one per name, shared by every device (a VRF without an RD is matched by
name), and NX-OS's `default` VRF is NetBox's global table. They're sent in
a slice of their own, before the addresses, with `enforce_unique` off: a
shared address (D33) would be refused in a VRF that enforces unique space. IOS secondary
addresses get role `secondary`. Link-local addresses, IPv6 fe80::/10 and IPv4
169.254.0.0/16, are left out: they aren't routable, and they repeat, a
hand-set fe80::1 on every interface, a 169.254 address on several tunnels
(D47).

Diode identifies an address by host address and VRF alone, so an address
another device already has would be moved off it. Such an address is shared
instead (D37): it goes through the NetBox API with the write token, one copy
per device, never through Diode (D33), and `check` warns, naming the other
device, so a duplicate that is a mistake stays visible. No prefixes: those come from BlueCat later.

The primary IP is its own slice, sent after the addresses have been read
back: NetBox only takes a primary IP that's already on one of the device's
interfaces. Which interface (D6): the device file's `management_interface`,
else `mgmt0` if it has an address, else the check fails.
"""

import ipaddress
import logging
import os
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxlabs.diode.sdk.ingester import VRF, Device, Entity, Interface, IPAddress, Site

from netboxsync.diode import TAG
from netboxsync.inputs import (
    IngestInput,
    device_addresses,
    device_interfaces,
    stack_devices,
)
from netboxsync.netbox import (
    CheckReport,
    IPAddressRecord,
    NetBoxError,
    NetBoxReader,
    VRFRecord,
)
from netboxsync.netbox_write import NETBOX_WRITE_TOKEN_ENV, AddressWriter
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
        if a.address.ip.is_link_local:  # fe80::/10 and 169.254.0.0/16 (D47)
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


def _device(inp: IngestInput, interface: str | None = None) -> Any:
    """The device, or the stack member an interface is on (D44)."""
    name = inp.device_for(interface) if interface else inp.facts.hostname
    return Device(name=name, site=Site(name=inp.device_file.site))


def _ip(inp: IngestInput, a: PlannedAddress, *, tags: bool = True) -> Any:
    return IPAddress(
        address=a.address,
        vrf=VRF(name=a.vrf) if a.vrf else None,
        assigned_object_interface=Interface(name=a.interface, device=_device(inp, a.interface)),
        role=SECONDARY if a.secondary else None,
        tags=[TAG] if tags else None,
    )


def build(inp: IngestInput) -> list[Any]:
    """Every address but the shared ones (D33), which Diode would move."""
    return [Entity(ip_address=_ip(inp, a)) for a in plan(inp) if not is_shared(inp, a)]


# -- VRFs (D33) --------------------------------------------------------------


def vrf_names(inp: IngestInput) -> list[str]:
    return sorted({a.vrf for a in plan(inp) if a.vrf})


def build_vrfs(inp: IngestInput) -> list[Any]:
    """Every VRF the addresses use, created or updated with enforce_unique off.

    No tag: VRFs are shared by every device, not this project's own (D17).
    """
    return [Entity(vrf=VRF(name=name, enforce_unique=False)) for name in vrf_names(inp)]


def _check_vrfs(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    names = vrf_names(inp)
    if not names:
        return
    found: dict[str, list[VRFRecord]] = {}
    for v in reader.vrfs(names):
        found.setdefault(v.name, []).append(v)
    new = [n for n in names if n not in found]
    several = [n for n in names if len(found.get(n, [])) > 1]
    turned_off = [n for n in names if len(found.get(n, [])) == 1 and found[n][0].enforce_unique]
    for name in several:
        report.errors.append(
            f"NetBox has {len(found[name])} VRFs named {name!r}: VRFs are one per name (D32)"
        )
    report.updates.append(f"VRFs (shared by name): {', '.join(names)}")
    if new:
        report.creates.append(f"VRF(s) {', '.join(new)}, enforce_unique off (D33)")
    if turned_off:
        report.updates.append(f"VRF(s) {', '.join(turned_off)}: enforce_unique turned off (D33)")


def verify_vrfs(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    names = vrf_names(inp)
    if not names:
        return []

    def compare() -> list[str]:
        found: dict[str, list[VRFRecord]] = {}
        for v in reader.vrfs(names):
            found.setdefault(v.name, []).append(v)
        problems = []
        for name in names:
            vrfs = found.get(name, [])
            if len(vrfs) != 1:
                problems.append(f"VRF {name!r}: {len(vrfs)} in NetBox, expected 1")
            elif vrfs[0].enforce_unique:
                problems.append(f"VRF {name!r} still has enforce_unique on")
        return problems

    return poll(compare, timeout, interval, sleep, clock)


# -- shared addresses (D33) ------------------------------------------------


def is_shared(inp: IngestInput, a: PlannedAddress) -> bool:
    return (a.host, a.vrf) in inp.shared_addresses


def _host(r: IPAddressRecord) -> str:
    return str(ipaddress.ip_interface(r.address).ip)


def _own_ids(inp: IngestInput, reader: NetBoxReader) -> set[int]:
    """The ids of the device's NetBox devices: a stack's members too (D44)."""
    return {device_id for device_id, _ in stack_devices(inp, reader) or []}


def find_shared(inp: IngestInput, reader: NetBoxReader) -> frozenset[tuple[str, str | None]]:
    """The addresses NetBox also has, in the same VRF, on another device (D37)."""
    if not collected(inp):
        return frozenset()
    planned = {(a.host, a.vrf) for a in plan(inp)}
    if not planned:
        return frozenset()
    own = _own_ids(inp, reader)
    return frozenset(
        key
        for r in reader.ip_addresses(addresses=sorted({host for host, _ in planned}))
        if (key := (_host(r), r.vrf)) in planned
        and r.device_id is not None
        and r.device_id not in own
    )


def write_shared(
    inp: IngestInput,
    reader: NetBoxReader,
    writer: Callable[[], AddressWriter] | None,
) -> list[str]:
    """Create or fix this device's copy of each shared address (D33).

    Only this device's copies are touched. `writer` None is a dry run: what
    would be written is returned and nothing is. Returns what was written.
    """
    todo = [a for a in plan(inp) if is_shared(inp, a)]
    if not todo:
        return []
    ports = device_interfaces(inp, reader)
    addresses = device_addresses(inp, reader)
    if ports is None or addresses is None:
        raise NetBoxError(f"device with chassis serial {inp.serial!r} not found")
    interface_ids = {i.name: i.id for i in ports}
    have = {(_host(r), r.vrf): r for r in addresses}
    client = writer() if writer is not None else None
    verb = "" if client is not None else "would be "
    done = []
    for a in todo:
        interface_id = interface_ids.get(a.interface)
        if interface_id is None:
            raise NetBoxError(f"interface {a.interface} isn't in NetBox; it holds {a.address}")
        where = f"{a.address} ({a.vrf or 'global'}) on {a.interface}"
        r = have.get((a.host, a.vrf))
        if r is None:
            fields: dict[str, Any] = {
                "address": a.address,
                "vrf": {"name": a.vrf} if a.vrf else None,
                "assigned_object_type": "dcim.interface",
                "assigned_object_id": interface_id,
                "tags": [{"name": TAG}],
            }
            if a.secondary:
                fields["role"] = SECONDARY
            if client is not None:
                new_id = _create(client, fields)
                done.append(f"shared address {where} created (#{new_id})")
            else:
                done.append(f"shared address {where} would be created")
            continue
        changes: dict[str, Any] = {}
        if r.address != a.address:
            changes["address"] = a.address
        if r.interface != a.interface:
            changes["assigned_object_type"] = "dcim.interface"
            changes["assigned_object_id"] = interface_id
        if a.secondary and r.role != SECONDARY:
            changes["role"] = SECONDARY
        if changes:
            if client is not None:
                client.update_ip_address(r.id, changes)
            done.append(f"shared address {where} {verb}updated (#{r.id}: {', '.join(changes)})")
    return done


def _create(client: AddressWriter, fields: dict[str, Any]) -> int:
    try:
        return client.create_ip_address(fields)
    except NetBoxError as exc:
        if "Duplicate IP address" not in str(exc):
            raise
        raise NetBoxError(
            f"{exc}. A shared address needs ENFORCE_GLOBAL_UNIQUE turned off in NetBox "
            "(global table; Admin > Configuration revisions) or enforce_unique off on the "
            "VRF (D33)"
        ) from exc


# -- checking --------------------------------------------------------------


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

    own = _own_ids(inp, reader)
    hostname = inp.facts.hostname
    known: dict[str, list[IPAddressRecord]] = {}
    for r in reader.ip_addresses(addresses=[a.host for a in planned]) if planned else []:
        known.setdefault(_host(r), []).append(r)
    creates = updates = 0
    shared: dict[tuple[str, str | None], PlannedAddress] = {}
    also: dict[tuple[str, str | None], list[IPAddressRecord]] = {}
    for a in planned:
        same = [r for r in known.get(a.host, []) if r.vrf == a.vrf]
        others = [r for r in same if r.device_id is not None and r.device_id not in own]
        if others:
            shared[(a.host, a.vrf)] = a
            also[(a.host, a.vrf)] = others
        elif same:
            updates += 1
        else:
            creates += 1
    if creates:
        report.creates.append(f"{creates} IP address(es)")
    if updates:
        report.updates.append(f"{updates} IP address(es) already in NetBox")
    if shared:
        listed = [
            f"{a.address} ({a.vrf or 'global'}) {a.interface}, also "
            + ", ".join(f"{r.device} {r.interface}" for r in also[key])
            for key, a in shared.items()
        ]
        report.warnings.append(
            f"{len(shared)} address(es) are on other devices too, and are written through "
            "the NetBox API with the write token, not Diode (D37): "
            + "; ".join(listed[:10])
            + (f" ... and {len(listed) - 10} more" if len(listed) > 10 else "")
        )
        if not os.environ.get(NETBOX_WRITE_TOKEN_ENV):
            report.errors.append(
                f"shared addresses are written with {NETBOX_WRITE_TOKEN_ENV}, which isn't set"
            )
    _check_vrfs(inp, reader, report)

    present = device_addresses(inp, reader)
    if present is not None:
        wanted = {(a.host, a.vrf) for a in planned}
        stale = [r for r in present if (_host(r), r.vrf) not in wanted]
        if stale:
            report.warnings.append(
                f"{len(stale)} address(es) on {hostname} in NetBox aren't on the device any "
                "more and are left as they are (prune, D26): "
                + ", ".join(f"{r.address} {r.interface}" for r in stale[:10])
            )

    _check_primary(inp, planned, set(shared), report)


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


def _check_primary(
    inp: IngestInput,
    planned: list[PlannedAddress],
    shared: set[tuple[str, str | None]],
    report: CheckReport,
) -> None:
    p = primary(inp)
    if p is not None:
        chosen = [a for a in (p.ip4, p.ip6) if a]
        for a in chosen:
            if (a.host, a.vrf) in shared:
                report.errors.append(
                    f"primary IP {a.address} is shared with another device: Diode would set "
                    "the other device's copy (D33). Use a management address of its own"
                )
        report.updates.append(
            f"primary IP: {', '.join(a.address for a in chosen)} on {p.interface}"
        )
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


def poll(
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
    shared: bool = False,
) -> list[str]:
    """Read the addresses back: the shared ones (D33), or the rest."""
    planned = [a for a in plan(inp) if is_shared(inp, a) == shared]
    if not planned:
        return []

    def compare() -> list[str]:
        found = device_addresses(inp, reader)
        if found is None:
            return [f"device with chassis serial {inp.serial!r} not found"]
        have = {(_host(r), r.vrf): r for r in found}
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

    return poll(compare, timeout, interval, sleep, clock)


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
        device = reader.devices(chassis_serial=inp.serial)
        if len(device) != 1:
            return [f"device with chassis serial {inp.serial!r} not found"]
        problems = []
        for field, want in (("primary_ip4", p.ip4), ("primary_ip6", p.ip6)):
            have = getattr(device[0], field)
            if want is not None and have != want.address:
                problems.append(f"device {field} is {have!r}, expected {want.address!r}")
        return problems

    return poll(compare, timeout, interval, sleep, clock)
