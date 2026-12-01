"""MAC addresses: one per interface that reports one, set as its primary MAC.

NetBox 4.6 keeps MAC addresses as objects of their own, assigned to an
interface, and the interface points at one as its primary MAC. Diode
matches a MAC address by MAC and interface (plugin 1.18.1), so the system
MAC that every NX-OS SVI reports becomes one object per SVI, as it should.

Two slices, like the addresses and the primary IP: NetBox only takes a
primary MAC that's already assigned to the interface. Every interface the
interfaces slice sends gets its MAC (Mahak). MACs gone from an interface are
left alone: `check` warns, `prune` will remove them (D26).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxlabs.diode.sdk.ingester import Device, Entity, Interface, MACAddress, Site

from netboxsync import interfaces
from netboxsync.addresses import poll
from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, NetBoxReader


@dataclass(frozen=True)
class PlannedMAC:
    interface: str
    #: Upper case, colon separated, as NetBox writes it.
    mac: str


def normalise(mac: str) -> str:
    """`aabb.ccdd.eeff`, `aa-bb-cc-dd-ee-ff`, ... -> `AA:BB:CC:DD:EE:FF`."""
    digits = "".join(c for c in mac if c.isalnum()).upper()
    if len(digits) != 12:
        raise ValueError(f"not a MAC address: {mac!r}")
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def plan(inp: IngestInput) -> list[PlannedMAC]:
    """A MAC for every interface the interfaces slice sends that reports one."""
    sent = {p.name for p in interfaces.plan(inp)}
    return [
        PlannedMAC(i.name, normalise(i.mac_address))
        for i in (inp.snapshot.get("interfaces") if sent else [])
        if i.name in sent and i.mac_address
    ]


def _interface(inp: IngestInput, name: str) -> Any:
    device = Device(name=inp.facts.hostname, site=Site(name=inp.device_file.site))
    return Interface(name=name, device=device)


def _mac(inp: IngestInput, m: PlannedMAC, *, tags: bool = True) -> Any:
    return MACAddress(
        mac_address=m.mac,
        assigned_object_interface=_interface(inp, m.interface),
        tags=[TAG] if tags else None,
    )


def build(inp: IngestInput) -> list[Any]:
    return [Entity(mac_address=_mac(inp, m)) for m in plan(inp)]


def build_primary(inp: IngestInput) -> list[Any]:
    entities = []
    for m in plan(inp):
        iface = _interface(inp, m.interface)
        iface.primary_mac_address.CopyFrom(_mac(inp, m, tags=False))
        entities.append(Entity(interface=iface))
    return entities


def _device_id(inp: IngestInput, reader: NetBoxReader) -> int | None:
    found = reader.devices(chassis_serial=inp.facts.serial_number)
    return found[0].id if len(found) == 1 else None


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    planned = plan(inp)
    if not planned:
        return
    device_id = _device_id(inp, reader)
    have = (
        {(r.mac, r.interface) for r in reader.mac_addresses(device_id)}
        if device_id is not None
        else set()
    )
    wanted = {(m.mac, m.interface) for m in planned}
    new = len(wanted - have)
    if new:
        report.creates.append(f"{new} MAC address(es)")
    if len(wanted) - new:
        report.updates.append(f"{len(wanted) - new} MAC address(es) already in NetBox")
    report.updates.append(f"primary MAC set on {len(planned)} interface(s)")
    stale = sorted(have - wanted, key=lambda k: (k[1] or "", k[0]))
    if stale:
        report.warnings.append(
            f"{len(stale)} MAC address(es) on {inp.facts.hostname} in NetBox aren't on the "
            "device any more and are left as they are (prune, D26): "
            + ", ".join(f"{mac} {iface}" for mac, iface in stale[:10])
        )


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
        device_id = _device_id(inp, reader)
        if device_id is None:
            return [f"device with chassis serial {inp.facts.serial_number!r} not found"]
        have = {(r.mac, r.interface) for r in reader.mac_addresses(device_id)}
        return [
            f"MAC address {m.mac} isn't on {m.interface}"
            for m in planned
            if (m.mac, m.interface) not in have
        ]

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
    planned = plan(inp)
    if not planned:
        return []

    def compare() -> list[str]:
        device_id = _device_id(inp, reader)
        if device_id is None:
            return [f"device with chassis serial {inp.facts.serial_number!r} not found"]
        have = {i.name: i.primary_mac for i in reader.interfaces(device_id)}
        return [
            f"interface {m.interface} primary MAC is {have.get(m.interface)!r}, expected {m.mac!r}"
            for m in planned
            if have.get(m.interface) != m.mac
        ]

    return poll(compare, timeout, interval, sleep, clock)
