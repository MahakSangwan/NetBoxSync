"""Slice 4: VRFs, IP addresses and the primary IP (D6, D32).

Every address the device reports goes on its interface, through Diode. VRFs
are one per name, shared by every device (a VRF without an RD is matched by
name), and NX-OS's `default` VRF is NetBox's global table. They're sent in
a slice of their own, before the addresses, with `enforce_unique` off: a
shared address (D33) would be refused in a VRF that enforces unique space. IOS secondary
addresses get role `secondary`. IPv6 link-local addresses are left out: they
aren't routable, and a hand-set fe80::1 repeats on every interface.

Diode identifies an address by host address and VRF alone, so an address
another device already has would be moved off it: `check` makes that an
error. Devices listed under each other's `shares_addresses_with` (a
replacement and the device it replaces) may have the same address: those
addresses go through the NetBox API with the write token, on both devices,
never through Diode (D33). No prefixes: those come from BlueCat later.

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
from netboxsync.inputs import IngestInput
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

    return _poll(compare, timeout, interval, sleep, clock)


# -- shared addresses (D33) ------------------------------------------------


def is_shared(inp: IngestInput, a: PlannedAddress) -> bool:
    return (a.host, a.vrf) in inp.shared_addresses


def _host(r: IPAddressRecord) -> str:
    return str(ipaddress.ip_interface(r.address).ip)


def _paired(inp: IngestInput, r: IPAddressRecord) -> bool:
    """Whether `r` is on a device this one may share addresses with."""
    listed = {n.lower() for n in inp.device_file.shares_addresses_with}
    return r.device is not None and r.device.lower() in listed


def _device_id(inp: IngestInput, reader: NetBoxReader) -> int | None:
    found = reader.devices(chassis_serial=inp.facts.serial_number)
    return found[0].id if len(found) == 1 else None


def find_shared(inp: IngestInput, reader: NetBoxReader) -> frozenset[tuple[str, str | None]]:
    """The addresses NetBox also has, in the same VRF, on a listed device."""
    if not inp.device_file.shares_addresses_with or not collected(inp):
        return frozenset()
    planned = {(a.host, a.vrf) for a in plan(inp)}
    if not planned:
        return frozenset()
    own = _device_id(inp, reader)
    return frozenset(
        key
        for r in reader.ip_addresses(addresses=sorted({host for host, _ in planned}))
        if (key := (_host(r), r.vrf)) in planned and r.device_id != own and _paired(inp, r)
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
    device_id = _device_id(inp, reader)
    if device_id is None:
        raise NetBoxError(f"device with chassis serial {inp.facts.serial_number!r} not found")
    interface_ids = {i.name: i.id for i in reader.interfaces(device_id)}
    have = {(_host(r), r.vrf): r for r in reader.ip_addresses(device_id=device_id)}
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

    device_id = _device_id(inp, reader)
    hostname = inp.facts.hostname
    known: dict[str, list[IPAddressRecord]] = {}
    for r in reader.ip_addresses(addresses=[a.host for a in planned]) if planned else []:
        known.setdefault(_host(r), []).append(r)
    creates = updates = 0
    shared: dict[tuple[str, str | None], PlannedAddress] = {}
    for a in planned:
        same = [r for r in known.get(a.host, []) if r.vrf == a.vrf]
        others = [r for r in same if r.device_id is not None and r.device_id != device_id]
        foreign = [r for r in others if not _paired(inp, r)]
        if foreign:
            report.errors.append(
                f"address {a.address} ({a.vrf or 'global'}) on {a.interface} is already "
                + ", ".join(_where(r) for r in foreign)
                + ": Diode would move it to this device. If the two devices really both have "
                "it (e.g. one replaces the other), list each under the other's "
                "shares_addresses_with (D33); a reused name for a site-local VRF needs that "
                "VRF listed as site-local (D32)"
            )
        elif others:
            shared[(a.host, a.vrf)] = a
        elif same:
            updates += 1
        else:
            creates += 1
    if creates:
        report.creates.append(f"{creates} IP address(es)")
    if updates:
        report.updates.append(f"{updates} IP address(es) already in NetBox")
    if shared:
        peers = sorted(
            {
                r.device
                for key in shared
                for r in known.get(key[0], [])
                if r.vrf == key[1] and r.device and _paired(inp, r)
            }
        )
        report.updates.append(
            f"{len(shared)} address(es) shared with {', '.join(peers)}, written through the "
            "NetBox API with the write token, not Diode (D33): "
            + ", ".join(f"{a.address} {a.interface}" for a in list(shared.values())[:10])
        )
        if not os.environ.get(NETBOX_WRITE_TOKEN_ENV):
            report.errors.append(
                f"shared addresses are written with {NETBOX_WRITE_TOKEN_ENV}, which isn't set"
            )
    _check_vrfs(inp, reader, report)

    if device_id is not None:
        wanted = {(a.host, a.vrf) for a in planned}
        stale = [
            r for r in reader.ip_addresses(device_id=device_id) if (_host(r), r.vrf) not in wanted
        ]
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
    shared: bool = False,
) -> list[str]:
    """Read the addresses back: the shared ones (D33), or the rest."""
    planned = [a for a in plan(inp) if is_shared(inp, a) == shared]
    if not planned:
        return []

    def compare() -> list[str]:
        device = reader.devices(chassis_serial=inp.facts.serial_number)
        if len(device) != 1:
            return [f"device with chassis serial {inp.facts.serial_number!r} not found"]
        have = {(_host(r), r.vrf): r for r in reader.ip_addresses(device_id=device[0].id)}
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
