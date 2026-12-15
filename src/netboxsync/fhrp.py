"""HSRP groups as NetBox FHRP groups (D48).

From netsdk's `hsrp_groups` (IOS and NX-OS): an FHRP group (protocol
`hsrp`, group ID, name), its virtual addresses (role `hsrp`, assigned to
the group) and this device's assignment to it (interface and configured
priority).

All of it through the NetBox API with the write token, never Diode: Diode
plugin 1.18.1 matches an FHRP group by its group ID alone
(`logical_fhrp_group_id`), so every "group 10" in the network would become
one group, and assignments and virtual addresses refer to the group.

A group is found by its primary virtual address and VRF: NetBox's address
assigned to an HSRP group with the same group ID. So a pair of routers lands
on one group, and group numbers reused elsewhere don't matter. The name is
not matched on; it's set when the group is created or has none, and a peer
reporting another name is warned about, not written (no flapping).

Each virtual address takes its prefix length from the interface address
that contains it (the SDK never assumes one); none: the group is skipped.
IPv6 groups (no IPv6 interface addresses collected, link-local virtual
addresses, D47) and groups without a virtual address yet are skipped too.
Left out: state, current priority (they change with the pair, D25),
version, preempt, timers, tracking and authentication (Mahak).
"""

import ipaddress
import os
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxsync import addresses
from netboxsync.addresses import poll
from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput, device_interfaces, stack_devices
from netboxsync.netbox import (
    CheckReport,
    FHRPAssignmentRecord,
    FHRPGroupRecord,
    IPAddressRecord,
    NetBoxError,
    NetBoxReader,
)
from netboxsync.netbox_write import NETBOX_WRITE_TOKEN_ENV, FHRPWriter
from netboxsync.snapshot import GetterStatus

#: NetBox's value for both the group's protocol and the address's role
#: (ipam/choices.py, v4.6.0).
HSRP = "hsrp"


@dataclass(frozen=True)
class PlannedGroup:
    interface: str
    group_id: int
    name: str
    priority: int
    #: None: the global table.
    vrf: str | None
    #: Virtual addresses with the interface's prefix length, primary first.
    addresses: tuple[str, ...]

    @property
    def primary(self) -> str:
        return _host(self.addresses[0])

    def __str__(self) -> str:
        return f"HSRP {self.group_id} on {self.interface} ({self.addresses[0]})"


@dataclass(frozen=True)
class Plan:
    groups: tuple[PlannedGroup, ...] = ()
    #: Why groups (or some of their addresses) are left out.
    skipped: tuple[str, ...] = ()


def _host(address: str) -> str:
    return str(ipaddress.ip_interface(address).ip)


def collected(inp: IngestInput) -> bool:
    return inp.snapshot.status("hsrp_groups") is GetterStatus.OK


def plan(inp: IngestInput) -> Plan:
    if not collected(inp):
        return Plan()
    reported = inp.snapshot.get("hsrp_groups")
    if not reported:
        return Plan()
    if not addresses.collected(inp):
        return Plan(skipped=("IP addresses weren't collected: no prefix lengths",))
    own: dict[str, list[tuple[Any, str | None]]] = {}
    for a in addresses.plan(inp):
        own.setdefault(a.interface, []).append((ipaddress.ip_interface(a.address), a.vrf))
    groups, skipped = [], []
    for g in reported:
        what = f"HSRP {g.group_id} on {g.interface}"
        v4 = [a for a in g.virtual_addresses if a.version == 4]
        if not v4:
            skipped.append(
                f"{what}: IPv6 only, not supported yet"
                if g.virtual_addresses
                else f"{what}: no virtual address configured or learned yet"
            )
            continue
        if g.priority is None:
            skipped.append(f"{what}: no configured priority reported")
            continue
        found = []
        for vip in v4:
            net = next(((n, vrf) for n, vrf in own.get(g.interface, []) if vip in n.network), None)
            if net is None:
                skipped.append(
                    f"{what}: virtual address {vip} isn't in any of {g.interface}'s subnets"
                    + ("; group left out" if vip == v4[0] else "; that address left out")
                )
                if vip == v4[0]:
                    break
                continue
            found.append((f"{vip}/{net[0].network.prefixlen}", net[1]))
        else:
            groups.append(
                PlannedGroup(
                    interface=g.interface,
                    group_id=g.group_id,
                    name=g.name or "",
                    priority=g.priority,
                    vrf=found[0][1],
                    addresses=tuple(a for a, _ in found),
                )
            )
    return Plan(tuple(groups), tuple(skipped))


# -- NetBox's side ------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    planned: PlannedGroup
    #: NetBox's group; None: to be created.
    group: FHRPGroupRecord | None
    #: Host address -> NetBox's record of it; None: to be created.
    records: dict[str, IPAddressRecord | None]
    #: Why it can't be written; None: it can.
    conflict: str | None = None


def resolve(groups: tuple[PlannedGroup, ...], reader: NetBoxReader) -> list[Resolved]:
    hosts = sorted({_host(a) for g in groups for a in g.addresses})
    known: dict[tuple[str, str | None], list[IPAddressRecord]] = {}
    for r in reader.ip_addresses(addresses=hosts) if hosts else []:
        known.setdefault((_host(r.address), r.vrf), []).append(r)
    ids = sorted({r.fhrp_group_id for rs in known.values() for r in rs if r.fhrp_group_id})
    netbox_groups = {g.id: g for g in reader.fhrp_groups(ids)} if ids else {}

    def describe(r: IPAddressRecord) -> str:
        if r.fhrp_group_id is not None:
            g = netbox_groups.get(r.fhrp_group_id)
            return f"the virtual address of NetBox's FHRP group #{r.fhrp_group_id}" + (
                f" ({g.protocol} {g.group_id})" if g else ""
            )
        return f"on {r.device} {r.interface}"

    resolved = []
    for p in groups:
        where = f"{p}: {p.primary} ({p.vrf or 'global'})"
        records: dict[str, IPAddressRecord | None] = {}
        conflict = None
        group = None
        for address in p.addresses:
            same = known.get((_host(address), p.vrf), [])
            if len(same) > 1:
                conflict = f"{where}: NetBox has {_host(address)} {len(same)} times"
            records[_host(address)] = same[0] if same else None
        first = records[p.primary]
        if conflict is None and first is not None:
            if first.fhrp_group_id is not None:
                group = netbox_groups.get(first.fhrp_group_id)
                if group is None or group.protocol != HSRP or group.group_id != p.group_id:
                    conflict = f"{where} is {describe(first)}, not HSRP group {p.group_id}"
                    group = None
            elif first.interface is not None:
                conflict = f"{where} is {describe(first)}, not a virtual address"
        if conflict is None:
            for host, rec in records.items():
                if rec is None or host == p.primary:
                    continue
                mine = group is not None and rec.fhrp_group_id == group.id
                if (rec.fhrp_group_id is not None and not mine) or rec.interface is not None:
                    conflict = f"{p}: virtual address {host} is {describe(rec)}"
        resolved.append(Resolved(p, group, records, conflict))
    return resolved


def _assignments(
    reader: NetBoxReader, resolved: list[Resolved]
) -> dict[tuple[int, int], FHRPAssignmentRecord]:
    """(group id, interface id) -> assignment, for the groups NetBox has."""
    ids = sorted({r.group.id for r in resolved if r.group is not None})
    found = reader.fhrp_assignments(groups=ids) if ids else []
    return {(a.group, a.interface_id): a for a in found if a.interface_id is not None}


def _ports(inp: IngestInput, reader: NetBoxReader) -> dict[str, int] | None:
    found = device_interfaces(inp, reader)
    return None if found is None else {i.name: i.id for i in found}


# -- check ------------------------------------------------------------------


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    status = inp.snapshot.status("hsrp_groups")
    if status is None:
        report.warnings.append(
            "HSRP groups weren't collected (a snapshot from before netsdk v0.1.4): "
            "collect again for FHRP groups (D48)"
        )
        return
    if status is GetterStatus.NOT_SUPPORTED:
        return
    if status is not GetterStatus.OK:
        report.warnings.append(f"HSRP groups weren't collected ({status.value}); skipped (D48)")
        return
    p = plan(inp)
    if p.skipped:
        report.warnings.append(
            f"{len(p.skipped)} HSRP group(s) or address(es) left out (D48): "
            + "; ".join(p.skipped[:10])
            + (f" ... and {len(p.skipped) - 10} more" if len(p.skipped) > 10 else "")
        )
    twice = Counter((g.primary, g.vrf) for g in p.groups)
    for (host, vrf), n in sorted(twice.items(), key=lambda x: (x[0][0], x[0][1] or "")):
        if n > 1:
            report.errors.append(
                f"HSRP virtual address {host} ({vrf or 'global'}) is on {n} of this device's "
                "groups (D48)"
            )
    if not p.groups:
        _check_stale(inp, reader, [], report)
        return
    resolved = resolve(p.groups, reader)
    report.errors.extend(f"{r.conflict} (D48)" for r in resolved if r.conflict)
    ok = [r for r in resolved if r.conflict is None]
    ports = _ports(inp, reader)
    have = _assignments(reader, ok)
    new_groups = [r for r in ok if r.group is None]
    new_addresses = sum(1 for r in ok for rec in r.records.values() if rec is None)
    to_assign = to_update = 0
    for r in ok:
        port = ports.get(r.planned.interface) if ports else None
        a = have.get((r.group.id, port)) if r.group and port else None
        if a is None:
            to_assign += 1
        elif a.priority != r.planned.priority:
            to_update += 1
        if r.group and r.group.name and r.planned.name and r.group.name != r.planned.name:
            report.warnings.append(
                f"{r.planned}: NetBox's FHRP group #{r.group.id} is named {r.group.name!r}, "
                f"this device says {r.planned.name!r}; NetBox's is kept (D48)"
            )
    if new_groups:
        report.creates.append(f"{len(new_groups)} FHRP group(s)")
    if new_addresses:
        report.creates.append(f"{new_addresses} HSRP virtual address(es)")
    if to_assign:
        report.creates.append(f"{to_assign} FHRP group assignment(s)")
    if to_update:
        report.updates.append(f"{to_update} FHRP group assignment priority(ies)")
    if len(ok) - len(new_groups):
        report.updates.append(f"{len(ok) - len(new_groups)} FHRP group(s) already in NetBox")
    if ok and not os.environ.get(NETBOX_WRITE_TOKEN_ENV):
        report.errors.append(
            f"FHRP groups are written with {NETBOX_WRITE_TOKEN_ENV}, which isn't set (D48)"
        )
    _check_stale(inp, reader, [r.group.id for r in ok if r.group], report)


def _check_stale(
    inp: IngestInput, reader: NetBoxReader, kept: list[int], report: CheckReport
) -> None:
    devices = stack_devices(inp, reader)
    ports = _ports(inp, reader)
    if devices is None or ports is None:
        return
    mine = set(ports.values())
    found = {
        a.id: a for device_id, _ in devices for a in reader.fhrp_assignments(device_id=device_id)
    }
    stale = [a for a in found.values() if a.interface_id in mine and a.group not in kept]
    if stale:
        report.warnings.append(
            f"{len(stale)} FHRP group assignment(s) in NetBox aren't on the device any more "
            "and are left as they are (prune, D26): "
            + ", ".join(f"{a.interface} -> group #{a.group}" for a in stale[:10])
        )


# -- writing ----------------------------------------------------------------


def write(
    inp: IngestInput,
    reader: NetBoxReader,
    writer: Callable[[], FHRPWriter] | None,
) -> list[str]:
    """Create or fix the groups, their virtual addresses and this device's
    assignments. `writer` None is a dry run. Returns what was written."""
    p = plan(inp)
    if not p.groups:
        return []
    resolved = resolve(p.groups, reader)
    conflicts = [r.conflict for r in resolved if r.conflict]
    if conflicts:
        raise NetBoxError("; ".join(conflicts))
    ports = _ports(inp, reader)
    if ports is None:
        raise NetBoxError(f"device with chassis serial {inp.serial!r} not found")
    have = _assignments(reader, resolved)
    client = writer() if writer is not None else None
    verb = "" if client is not None else "would be "
    done = []
    for r in resolved:
        g = r.planned
        port = ports.get(g.interface)
        if port is None:
            raise NetBoxError(f"interface {g.interface} isn't in NetBox; it has {g}")
        group_id = r.group.id if r.group else None
        if group_id is None:
            fields: dict[str, Any] = {
                "protocol": HSRP,
                "group_id": g.group_id,
                "name": g.name,
                "tags": [{"name": TAG}],
            }
            group_id = client.create_fhrp_group(fields) if client else None
            done.append(
                f"FHRP group for {g} {verb}created" + (f" (#{group_id})" if group_id else "")
            )
        elif g.name and not (r.group and r.group.name):
            if client:
                client.update_fhrp_group(group_id, {"name": g.name})
            done.append(f"FHRP group #{group_id} {verb}named {g.name!r}")
        for address in g.addresses:
            rec = r.records[_host(address)]
            target = {
                "assigned_object_type": "ipam.fhrpgroup",
                "assigned_object_id": group_id,
            }
            if rec is None:
                if client:
                    client.create_ip_address(
                        {
                            "address": address,
                            "vrf": {"name": g.vrf} if g.vrf else None,
                            "role": HSRP,
                            "tags": [{"name": TAG}],
                            **target,
                        }
                    )
                done.append(f"virtual address {address} ({g.vrf or 'global'}) {verb}created")
                continue
            changes: dict[str, Any] = {}
            if rec.address != address:
                changes["address"] = address
            if rec.role != HSRP:
                changes["role"] = HSRP
            if rec.fhrp_group_id != group_id:
                changes.update(target)
            if changes:
                if client:
                    client.update_ip_address(rec.id, changes)
                done.append(
                    f"virtual address {address} {verb}updated (#{rec.id}: {', '.join(changes)})"
                )
        a = have.get((group_id, port)) if group_id else None
        if a is None:
            if client and group_id:
                client.create_fhrp_assignment(
                    {
                        "group": group_id,
                        "interface_type": "dcim.interface",
                        "interface_id": port,
                        "priority": g.priority,
                    }
                )
            done.append(f"{g.interface} {verb}assigned to {g}, priority {g.priority}")
        elif a.priority != g.priority:
            if client:
                client.update_fhrp_assignment(a.id, {"priority": g.priority})
            done.append(f"{g.interface}'s priority in {g} {verb}set to {g.priority}")
    return done


# -- reading back -----------------------------------------------------------


def verify(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    p = plan(inp)
    if not p.groups:
        return []

    def compare() -> list[str]:
        resolved = resolve(p.groups, reader)
        ports = _ports(inp, reader) or {}
        have = _assignments(reader, resolved)
        problems = []
        for r in resolved:
            g = r.planned
            if r.conflict:
                problems.append(r.conflict)
                continue
            if r.group is None:
                problems.append(f"{g}: NetBox has no FHRP group with {g.primary}")
                continue
            for address in g.addresses:
                rec = r.records[_host(address)]
                if rec is None or rec.fhrp_group_id != r.group.id:
                    problems.append(f"{g}: {address} isn't on FHRP group #{r.group.id}")
                elif rec.address != address or rec.role != HSRP:
                    problems.append(
                        f"{g}: {_host(address)} is {rec.address} role {rec.role!r}, "
                        f"expected {address} role {HSRP!r}"
                    )
            a = have.get((r.group.id, ports.get(g.interface, -1)))
            if a is None:
                problems.append(f"{g}: {g.interface} isn't assigned to FHRP group #{r.group.id}")
            elif a.priority != g.priority:
                problems.append(f"{g}: priority is {a.priority}, expected {g.priority}")
        return problems

    return poll(compare, timeout, interval, sleep, clock)
