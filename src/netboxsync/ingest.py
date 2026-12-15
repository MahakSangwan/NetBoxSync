"""Turning a snapshot into Diode entities, one slice at a time (D22).

A slice builds entities from the ingest input, checks what it can against
NetBox beforehand, and reads NetBox back afterwards. Slices are sent one at a
time, each read back before the next, because Diode doesn't promise to apply
a request in order: an interface applied before its device would create a
placeholder device.

A slice either builds Diode entities or, where Diode can't do the job, writes
through the NetBox API with the write token itself (D1, D33).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from netboxsync import addresses, cables, devices, fhrp, interfaces, macs, stacks, vlans, vpc
from netboxsync.config import DeviceFile
from netboxsync.inputs import FEXType, IngestInput, InterfaceView
from netboxsync.netbox import CheckReport, DeviceTypeRecord, NetBoxReader
from netboxsync.netbox_write import SliceWriter
from netboxsync.snapshot import GetterStatus, Snapshot


@dataclass(frozen=True)
class Slice:
    name: str
    build: Callable[[IngestInput], Sequence[Any]]
    check: Callable[[IngestInput, NetBoxReader, CheckReport], None]
    #: Reads NetBox back until it matches, or the timeout (seconds); returns
    #: what still doesn't match.
    verify: Callable[[IngestInput, NetBoxReader, float], list[str]]
    #: For a slice written through the NetBox API, not Diode: writes (no
    #: writer: a dry run, nothing written) and returns what it wrote.
    write: (
        Callable[[IngestInput, NetBoxReader, Callable[[], SliceWriter] | None], list[str]] | None
    ) = None


def _verify_device(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    result = devices.verify(inp, reader, timeout=timeout)
    if result.device is None:
        return [f"NetBox has no device with chassis serial {inp.serial!r}"]
    return [
        f"device #{result.device.id} {key} is {have!r}, expected {want!r}"
        for key, (want, have) in result.differences.items()
    ]


def _verify_interfaces(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return interfaces.verify(inp, reader, timeout=timeout)


def _verify_addresses(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return addresses.verify(inp, reader, timeout=timeout)


def _verify_macs(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return macs.verify(inp, reader, timeout=timeout)


def _verify_primary_macs(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return macs.verify_primary(inp, reader, timeout=timeout)


def _checked_with_macs(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The primary MACs are checked with the MAC addresses."""


def _verify_vlans(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return vlans.verify_vlans(inp, reader, timeout=timeout)


def _verify_ports(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return vlans.verify_ports(inp, reader, timeout=timeout)


def _checked_with_vlans(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The switchports are checked with the VLANs (they need the same list)."""


def _verify_vrfs(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return addresses.verify_vrfs(inp, reader, timeout=timeout)


def _verify_shared(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return addresses.verify(inp, reader, timeout=timeout, shared=True)


def _verify_fhrp(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return fhrp.verify(inp, reader, timeout=timeout)


def _nothing_for_diode(inp: IngestInput) -> list[Any]:
    return []


def _verify_primary(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return addresses.verify_primary(inp, reader, timeout=timeout)


def _verify_members(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return stacks.verify_members(inp, reader, timeout=timeout)


def _verify_adoption(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return cables.verify_adoption(inp, reader, timeout=timeout)


def _verify_placeholders(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return cables.verify_placeholders(inp, reader, timeout=timeout)


def _verify_placeholder_ports(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return cables.verify_placeholder_ports(inp, reader, timeout=timeout)


def _verify_vpc_peer(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return vpc.verify_peer(inp, reader, timeout=timeout)


def _verify_cables(inp: IngestInput, reader: NetBoxReader, timeout: float) -> list[str]:
    return cables.verify(inp, reader, timeout=timeout)


def _checked_with_addresses(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The primary IP is checked with the addresses (it needs the same list)."""


#: In ingest order: later slices refer to objects earlier ones created.
SLICES: list[Slice] = [
    # A placeholder for this device gets its chassis serial first, so the
    # devices slice finds it by that and takes it over (D41 b2).
    # Its other placeholders go first, through the API: Diode can't delete (D41).
    Slice(
        "replace placeholders",
        cables.nothing,
        cables.checked_with_adoption,
        cables.verify_removed,
        write=cables.delete_placeholders,
    ),
    Slice("adopt placeholder", cables.build_adoption, cables.check_adoption, _verify_adoption),
    # A stack's other members first: one renamed away from the hostname gives
    # the name up before the devices slice sends it (D44).
    Slice("stack members", stacks.build_members, stacks.check_members, _verify_members),
    Slice("devices", devices.build, devices.check, _verify_device),
    # Diode would split the chassis on a new master: the NetBox API sets it (D44).
    Slice(
        "stack master",
        stacks.nothing,
        stacks.checked_with_members,
        stacks.verify_master,
        write=stacks.set_master,
    ),
    # NetBox named new members' ports "1/..." (D44): renumbered through the API.
    Slice(
        "stack ports",
        stacks.nothing,
        stacks.checked_with_members,
        stacks.verify_renumbered,
        write=stacks.renumber_ports,
    ),
    Slice("interfaces", interfaces.build, interfaces.check, _verify_interfaces),
    Slice("MAC addresses", macs.build, macs.check, _verify_macs),
    # NetBox only takes a primary MAC already assigned to the interface.
    Slice("primary MACs", macs.build_primary, _checked_with_macs, _verify_primary_macs),
    Slice("VLANs", vlans.build_vlans, vlans.check_vlans, _verify_vlans),
    # The VLANs must exist before a switchport refers to them (D22).
    Slice("switchports", vlans.build_ports, _checked_with_vlans, _verify_ports),
    # Before any address: a VRF that enforces unique space refuses a shared one.
    Slice("VRFs", addresses.build_vrfs, _checked_with_addresses, _verify_vrfs),
    # Never through Diode, which would move the other device's copy (D33).
    Slice(
        "shared IP addresses",
        _nothing_for_diode,
        _checked_with_addresses,
        _verify_shared,
        write=addresses.write_shared,
    ),
    Slice("IP addresses", addresses.build, addresses.check, _verify_addresses),
    Slice("primary IP", addresses.build_primary, _checked_with_addresses, _verify_primary),
    # After the addresses (prefix lengths, VRFs); Diode would merge groups by number (D48).
    Slice("FHRP groups", _nothing_for_diode, fhrp.check, _verify_fhrp, write=fhrp.write),
    # Neighbours NetBox doesn't have; then their ports, once the device is there (D41).
    Slice(
        "placeholders",
        cables.build_placeholders,
        cables.checked_with_cables,
        _verify_placeholders,
    ),
    Slice(
        "placeholder ports",
        cables.build_placeholder_ports,
        cables.checked_with_cables,
        _verify_placeholder_ports,
    ),
    # Diode can't delete: a cable CDP/LLDP contradicts goes first, through the API (D41).
    Slice(
        "stale cables",
        cables.nothing,
        cables.checked_with_cables,
        cables.verify_removed,
        write=cables.remove_stale,
    ),
    Slice("cables", cables.build, cables.check, _verify_cables),
    # After the cables slices: the peer may be a placeholder they create (D45).
    Slice("vPC peer", vpc.build_peer, vpc.check, _verify_vpc_peer),
]


def check_snapshot(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    """The checks that need the device's own data, added to `report`."""
    for s in SLICES:
        s.check(inp, reader, report)


def _member_types(
    inp: IngestInput, reader: NetBoxReader
) -> tuple[dict[int, DeviceTypeRecord | None], frozenset[int]]:
    """Each stack member's type by switch number, and which of those types still
    name their ports "1/..." rather than "{vc_position:1}/..." (D44)."""
    by_model: dict[str, DeviceTypeRecord | None] = {}
    unrenamed: set[int] = set()
    for member in inp.stack:
        if member.model in by_model:
            continue
        found = [
            t
            for t in reader.device_types(part_number=member.model)
            if t.manufacturer == inp.facts.vendor and t.part_number == member.model
        ]
        by_model[member.model] = found[0] if len(found) == 1 else None
        if len(found) == 1:
            names = reader.interface_templates(found[0].id)
            if any(stacks.template_name(n) != n for n in names):
                unrenamed.add(found[0].id)
    return {m.number: by_model[m.model] for m in inp.stack}, frozenset(unrenamed)


def resolve(
    device_file: DeviceFile,
    snapshot: Snapshot,
    reader: NetBoxReader | None,
    *,
    domains: tuple[str, ...] = (),
    in_run: tuple[str, ...] = (),
) -> IngestInput:
    """The ingest input, with what NetBox has (when there's a reader).

    `in_run`: the hostnames of the other devices this run ingests (D41).
    """
    inp = IngestInput(device_file, snapshot, domains=domains, in_run=in_run)
    if reader is None:
        return inp
    found = devices.netbox_device_types(inp, reader)
    device_type = found[0] if len(found) == 1 else None

    # A standalone device's `{vc_position:1}` templates name its ports "1/..." (D44).
    templates = (
        stacks.resolve_templates(reader.interface_templates(device_type.id))
        if device_type is not None
        else {}
    )
    member_types, unrenamed = _member_types(inp, reader)
    placeholders = cables.own_placeholders(inp, reader)
    device = [d for d in reader.devices(chassis_serial=inp.serial) if not cables.is_placeholder(d)]
    device_exists = bool(device)
    adopting = replace(
        inp, device_type=device_type, placeholders=placeholders, device_exists=device_exists
    ).adopting
    if not device and adopting is not None:
        device = [adopting]  # its interfaces become this device's (D41 b2)
    present = reader.interfaces(device[0].id) if len(device) == 1 else []
    if inp.stack:
        # Each member's own ports, from its type and from its device (D44).
        head = inp.stack[0].number
        templates = stacks.member_templates(
            reader.interface_templates(device_type.id) if device_type else {}, head
        )
        present = [i for i in present if inp.owner(i.name) is None]
        for member in inp.stack[1:]:
            t = member_types.get(member.number)
            if t is not None:
                for port, port_type in stacks.member_templates(
                    reader.interface_templates(t.id), member.number
                ).items():
                    if inp.owner(port) == member.number:
                        templates[port] = port_type
            member_device = reader.devices(chassis_serial=member.serial_number)
            if len(member_device) == 1:
                present += [
                    i
                    for i in reader.interfaces(member_device[0].id)
                    if inp.owner(i.name) == member.number
                ]
    current = {i.name: i.type for i in present}
    current_lags = {i.name: i.lag for i in present if i.lag}

    fexes = []
    if snapshot.status("fexes") is GetterStatus.OK:
        for fex in snapshot.get("fexes"):
            types = [
                t
                for t in (reader.device_types(part_number=fex.model) if fex.model else [])
                if t.manufacturer == inp.facts.vendor and t.part_number == fex.model
            ]
            if len(types) != 1:
                fexes.append(FEXType(fex.fex_id, fex.model))
                continue
            ports = {
                name: type_
                for template, type_ in reader.interface_templates(types[0].id).items()
                if (name := interfaces.fex_template_name(template, fex.fex_id))
            }
            fexes.append(FEXType(fex.fex_id, fex.model, found=True, ports=ports))
    view = InterfaceView(
        templates=templates,
        current=current,
        current_lags=current_lags,
        records={i.name: i for i in present},
        fexes=tuple(fexes),
    )
    resolved = IngestInput(
        device_file,
        snapshot,
        device_type,
        view,
        shared_addresses=addresses.find_shared(inp, reader),
        vlans=tuple(reader.vlans(sorted(vlans.device_vlans(inp)))),
        location_path=devices.location_path(device_file, reader),
        domains=domains,
        in_run=in_run,
        placeholders=placeholders,
        device_exists=device_exists,
        member_types=member_types,
        unrenamed_types=unrenamed,
    )
    neighbours, placeholder_types = cables.resolve(resolved, reader)
    return replace(resolved, neighbours=neighbours, neighbour_types=placeholder_types)
