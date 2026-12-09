"""Everything one ingest works from: the device file, a snapshot, and NetBox's view."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from netboxsync.config import DeviceFile
from netboxsync.drivers import DRIVERS, Driver
from netboxsync.netbox import (
    DeviceRecord,
    DeviceTypeRecord,
    InterfaceRecord,
    IPAddressRecord,
    MACAddressRecord,
    NetBoxReader,
    Ref,
    VLANRecord,
)
from netboxsync.snapshot import GetterStatus, Snapshot

#: A stack member's own port: three numbers, the first its switch number (D44).
_MEMBER_PORT = re.compile(r"^(?!Ethernet\d)[A-Za-z-]+(\d+)/\d+/\d+$")


def stack_members(snapshot: Snapshot, *, alone: bool = False) -> tuple[Any, ...]:
    """The stack's members by switch number; () unless it's a stack of two or more
    (or, with `alone`, a stackable switch on its own too) (D44)."""
    if snapshot.status("stack_members") is not GetterStatus.OK:
        return ()
    members = tuple(sorted(snapshot.get("stack_members"), key=lambda m: m.number))
    return members if len(members) > 1 or (alone and members) else ()


def model_of(snapshot: Snapshot) -> str:
    """The device's product ID, as `show inventory` has it: the type's part number (D29).

    IOS facts read the model from `show version`'s `cisco WS-C3750-24TS (...)`
    line, which leaves off the licence suffix that `Model number`, the stack
    members and the inventory have ("WS-C3750-24TS-S"). So: the model of the
    stack member the device is (the lowest-numbered, D44); else the inventory
    item with the chassis serial; else the facts'.
    """
    facts = snapshot.get("facts")
    members = stack_members(snapshot, alone=True)
    if members:
        # A stack's device is its lowest-numbered switch (D44).
        return str(members[0].model)
    if snapshot.status("inventory") is GetterStatus.OK:
        for item in snapshot.get("inventory"):
            if item.part_id and item.serial_number == facts.serial_number:
                return str(item.part_id)
    return str(facts.model)


def short_model(snapshot: Snapshot) -> str | None:
    """`show version`'s model where it's the product ID less its licence
    suffix ("WS-C3560E-48PD" for "WS-C3560E-48PD-S"): types imported before
    the model came from the inventory have it as their part number. None
    otherwise; in a stack it may be another switch's model (D44)."""
    facts_model = str(snapshot.get("facts").model or "")
    model = model_of(snapshot)
    if facts_model and model != facts_model and model.startswith(facts_model + "-"):
        return facts_model
    return None


@dataclass(frozen=True)
class FEXType:
    """A FEX attached to the device, and its type in NetBox (D30)."""

    fex_id: int
    model: str | None
    #: False when NetBox has no type for the model (by part number).
    found: bool = False
    #: The type's interface templates under the parent's names
    #: ("Ethernet1/1/3" -> "Ethernet105/1/3"): name -> type.
    ports: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class InterfaceView:
    """The interfaces NetBox has, or will have, before slice 2 runs (D30).

    Template interfaces keep NetBox's type. Every other interface is slice 2's
    own, so its type is worked out again on each run: a FEX port created as
    `other` before its FEX type was imported gets the real type later.
    """

    #: The device type's interface templates: name -> type.
    templates: Mapping[str, str] = field(default_factory=dict)
    #: The device's interfaces in NetBox now (empty for a new device): name -> type.
    current: Mapping[str, str | None] = field(default_factory=dict)
    #: Of those, the LAG members: name -> port-channel.
    current_lags: Mapping[str, str] = field(default_factory=dict)
    #: The same interfaces as NetBox has them, for slice 5 (switchports).
    records: Mapping[str, InterfaceRecord] = field(default_factory=dict)
    fexes: tuple[FEXType, ...] = ()


@dataclass(frozen=True)
class FarDevice:
    """A NetBox device a neighbour may be, with its interfaces (D41)."""

    record: DeviceRecord
    interfaces: Mapping[str, InterfaceRecord] = field(default_factory=dict)
    #: For a stack: the member device holding each port, when it isn't
    #: `record` (D44).
    owners: Mapping[str, DeviceRecord] = field(default_factory=dict)

    def owner(self, port: str) -> DeviceRecord:
        return self.owners.get(port, self.record)


@dataclass(frozen=True)
class IngestInput:
    device_file: DeviceFile
    snapshot: Snapshot
    #: The device's type in NetBox, found by part number (D29). None when it
    #: wasn't looked up (a dry run with --no-check) or isn't there; the device
    #: check reports the latter, so nothing is sent without it.
    device_type: DeviceTypeRecord | None = None
    #: None when NetBox wasn't read (a dry run with --no-check).
    interface_view: InterfaceView | None = None
    #: Addresses (host, VRF) NetBox also has on another device (D33, D37):
    #: written through the NetBox API, not Diode.
    shared_addresses: frozenset[tuple[str, str | None]] = frozenset()
    #: Every VLAN NetBox has with one of the device's VIDs (global or not);
    #: None when NetBox wasn't read.
    vlans: tuple[VLANRecord, ...] | None = None
    #: The device file's location as NetBox has it, then its parent locations
    #: up to the top; empty when it's new or NetBox wasn't read.
    location_path: tuple[Ref, ...] = ()
    #: NetBox devices by neighbour name (domain and brackets removed, lower
    #: case); None when NetBox wasn't read (D41).
    neighbours: Mapping[str, tuple[FarDevice, ...]] | None = None
    #: Domains a hostname may end with, from the settings file (D42).
    domains: tuple[str, ...] = ()
    #: For placeholders: NetBox's type per CDP part number, with its interface
    #: template names; a part number missing here gets the generic type (D41).
    neighbour_types: Mapping[str, tuple[DeviceTypeRecord, frozenset[str]]] = field(
        default_factory=dict
    )
    #: The other devices this run ingests (hostnames): neighbours among them
    #: get no placeholder; their own ingest makes the cable (D41).
    in_run: tuple[str, ...] = ()
    #: Placeholders NetBox has for this very device (D41 b2): by its name, or
    #: by the serial an NX-OS neighbour advertised for it.
    placeholders: tuple[DeviceRecord, ...] = ()
    #: NetBox has this device itself (by chassis serial), not as a placeholder.
    device_exists: bool = False
    #: For a stack: each other member's type in NetBox by switch number (None:
    #: missing), and the ids of those types whose templates lack
    #: `{vc_position}` (D44).
    member_types: Mapping[int, DeviceTypeRecord | None] = field(default_factory=dict)
    unrenamed_types: frozenset[int] = frozenset()

    @property
    def adopting(self) -> DeviceRecord | None:
        """The placeholder this ingest takes over: one of this device's own type
        (the oldest, if there are several), unless NetBox has the device itself."""
        if self.device_exists or self.device_type is None:
            return None
        same = [p for p in self.placeholders if p.device_type_id == self.device_type.id]
        return min(same, key=lambda p: p.id) if same else None

    @property
    def discarded(self) -> tuple[DeviceRecord, ...]:
        """This device's other placeholders: deleted and replaced (D41)."""
        keep = self.adopting
        return tuple(p for p in self.placeholders if keep is None or p.id != keep.id)

    @property
    def driver(self) -> Driver:
        return DRIVERS[self.snapshot.driver]

    @property
    def stack(self) -> tuple[Any, ...]:
        """The stack's members by switch number; () for a device on its own (D44)."""
        return stack_members(self.snapshot)

    @property
    def serial(self) -> str:
        """The device's chassis serial: a stack's is its lowest-numbered switch's,
        which is named by the hostname (D44); the facts' serial is the master's."""
        stack = self.stack
        return str(stack[0].serial_number) if stack else str(self.facts.serial_number)

    def owner(self, interface: str) -> int | None:
        """The switch number of the stack member whose port this is; None when it
        isn't a stack, or the port is the hostname device's (D44)."""
        stack = self.stack
        m = _MEMBER_PORT.match(interface) if stack else None
        if m is None or int(m.group(1)) == stack[0].number:
            return None
        return int(m.group(1))

    def device_for(self, interface: str) -> str:
        """The NetBox device an interface is on: its stack member's, else the
        hostname's (D44)."""
        number = self.owner(interface)
        if number is None:
            return str(self.facts.hostname)
        return f"{self.facts.hostname}:{number}"

    def member_name(self, member: Any) -> str:
        """Its NetBox name: the hostname for the lowest-numbered switch, else
        `<hostname>:<number>` (D44)."""
        stack = self.stack
        if not stack or member.number == stack[0].number:
            return str(self.facts.hostname)
        return f"{self.facts.hostname}:{member.number}"

    @property
    def model(self) -> str:
        """The device's product ID: its type's part number (`model_of`)."""
        return model_of(self.snapshot)

    @property
    def facts(self) -> Any:
        """The snapshot's facts (an IOSFacts or NXOSFacts); facts are always ok (D8)."""
        return self.snapshot.get("facts")


# -- reading NetBox back across a stack's devices (D44) -------------------------


def stack_devices(inp: IngestInput, reader: NetBoxReader) -> list[tuple[int, int | None]] | None:
    """(device id, the switch number whose ports it holds; None: the hostname
    device's) for each of the device's NetBox devices; None when the device
    itself isn't there. Found by chassis serial."""
    found = reader.devices(chassis_serial=inp.serial)
    if len(found) != 1:
        return None
    result: list[tuple[int, int | None]] = [(found[0].id, None)]
    for member in inp.stack[1:]:
        records = reader.devices(chassis_serial=member.serial_number)
        if len(records) == 1:
            result.append((records[0].id, member.number))
    return result


def device_interfaces(inp: IngestInput, reader: NetBoxReader) -> list[InterfaceRecord] | None:
    """The device's interfaces, each from the stack member that owns it."""
    devices = stack_devices(inp, reader)
    if devices is None:
        return None
    return [
        i
        for device_id, number in devices
        for i in reader.interfaces(device_id)
        if inp.owner(i.name) == number
    ]


def device_macs(inp: IngestInput, reader: NetBoxReader) -> list[MACAddressRecord] | None:
    devices = stack_devices(inp, reader)
    if devices is None:
        return None
    return [
        r
        for device_id, number in devices
        for r in reader.mac_addresses(device_id)
        if inp.owner(r.interface or "") == number
    ]


def device_addresses(inp: IngestInput, reader: NetBoxReader) -> list[IPAddressRecord] | None:
    devices = stack_devices(inp, reader)
    if devices is None:
        return None
    return [
        r
        for device_id, number in devices
        for r in reader.ip_addresses(device_id=device_id)
        if inp.owner(r.interface or "") == number
    ]
