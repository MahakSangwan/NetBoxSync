"""Everything one ingest works from: the device file, a snapshot, and NetBox's view."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from netboxsync.config import DeviceFile
from netboxsync.drivers import DRIVERS, Driver
from netboxsync.netbox import (
    DeviceRecord,
    DeviceTypeRecord,
    InterfaceRecord,
    Ref,
    VLANRecord,
)
from netboxsync.snapshot import GetterStatus, Snapshot


def model_of(snapshot: Snapshot) -> str:
    """The device's product ID, as `show inventory` has it: the type's part number (D29).

    IOS facts read the model from `show version`'s `cisco WS-C3750-24TS (...)`
    line, which leaves off the licence suffix that `Model number`, the stack
    members and the inventory have ("WS-C3750-24TS-S"). So: the stack master's
    model; else the inventory item with the chassis serial; else the facts'.
    """
    facts = snapshot.get("facts")
    if snapshot.status("stack_members") is GetterStatus.OK:
        for member in snapshot.get("stack_members"):
            if member.master and member.model:
                return str(member.model)
    if snapshot.status("inventory") is GetterStatus.OK:
        for item in snapshot.get("inventory"):
            if item.part_id and item.serial_number == facts.serial_number:
                return str(item.part_id)
    return str(facts.model)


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

    @property
    def adopting(self) -> DeviceRecord | None:
        """The placeholder this ingest takes over: the only one, of this device's type."""
        if len(self.placeholders) != 1 or self.device_type is None:
            return None
        ph = self.placeholders[0]
        return ph if ph.device_type_id == self.device_type.id else None

    @property
    def driver(self) -> Driver:
        return DRIVERS[self.snapshot.driver]

    @property
    def model(self) -> str:
        """The device's product ID: its type's part number (`model_of`)."""
        return model_of(self.snapshot)

    @property
    def facts(self) -> Any:
        """The snapshot's facts (an IOSFacts or NXOSFacts); facts are always ok (D8)."""
        return self.snapshot.get("facts")
