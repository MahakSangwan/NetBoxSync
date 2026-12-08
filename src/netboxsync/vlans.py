"""Slice 5: global VLANs, and each switchport's mode and VLANs (D35).

A VID is the same VLAN on every device at every site (Mahak), so VLAN 10 is
one global NetBox VLAN: no site (deprecated for VLANs in NetBox 4.6) and no
group, matched by Diode on VID alone. Only missing VLANs are sent, named as
the first device to send them names them; an existing VLAN is never changed,
and a device that names it otherwise gets one warning line (Mahak: names are
corrected by hand). IOS's reserved VLANs 1002-1005 are left out.

Switchports: access -> `access` with the access VLAN untagged; a trunk
allowing every VLAN -> `tagged-all`, otherwise `tagged` with its allowed
VLANs; the native VLAN untagged. VLANs the device doesn't have are left off
with a warning (Mahak). An interface NetBox has in a mode that the device no
longer lists as a switchport gets its mode cleared, and NetBox then drops its
VLANs itself (`Interface.save()`, v4.6.0). A switchport that is neither
access nor trunk (dynamic, fex-fabric) is left alone.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from netboxlabs.diode.sdk.ingester import VLAN, Device, Entity, Interface, Site

from netboxsync import interfaces
from netboxsync.addresses import poll
from netboxsync.inputs import IngestInput, device_interfaces
from netboxsync.netbox import CheckReport, NetBoxReader, VLANRecord
from netboxsync.snapshot import GetterStatus

IOS_RESERVED = range(1002, 1006)
ACCESS, TAGGED, TAGGED_ALL = "access", "tagged", "tagged-all"
#: Sent to clear the mode.
NO_MODE = ""
MAX_LISTED = 10


def _ok(inp: IngestInput, getter: str) -> bool:
    return inp.snapshot.status(getter) is GetterStatus.OK


def device_vlans(inp: IngestInput) -> dict[int, str]:
    """The device's VLANs: VID -> name (Cisco's default name when it has none)."""
    if not _ok(inp, "vlans"):
        return {}
    return {
        v.vlan_id: v.name or f"VLAN{v.vlan_id:04d}"
        for v in inp.snapshot.get("vlans")
        if not (inp.snapshot.driver == "cisco-ios" and v.vlan_id in IOS_RESERVED)
    }


def _site(inp: IngestInput) -> Any:
    return Site(name=inp.device_file.site)


def _global(vlans: Iterable[VLANRecord] | None) -> dict[int, list[VLANRecord]]:
    found: dict[int, list[VLANRecord]] = {}
    for v in vlans or ():
        if v.is_global:
            found.setdefault(v.vid, []).append(v)
    return found


def _scope(v: VLANRecord) -> str:
    return f"group {v.group!r}" if v.group is not None else f"site {v.site!r}"


# -- VLANs -----------------------------------------------------------------


def build_vlans(inp: IngestInput) -> list[Any]:
    """The device's VLANs NetBox doesn't have yet; existing ones aren't touched."""
    have = _global(inp.vlans)
    return [
        Entity(vlan=VLAN(vid=vid, name=name))
        for vid, name in sorted(device_vlans(inp).items())
        if vid not in have
    ]


def check_vlans(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    if not _ok(inp, "vlans"):
        status = inp.snapshot.status("vlans")
        report.warnings.append(
            f"VLANs weren't collected ({status.value if status else 'missing'}); the VLAN and "
            "switchport slices are skipped"
        )
        return
    wanted = device_vlans(inp)
    glob = _global(inp.vlans)
    scoped: dict[int, list[VLANRecord]] = {}
    for v in inp.vlans or ():
        if not v.is_global:
            scoped.setdefault(v.vid, []).append(v)
    new, renamed = [], []
    for vid, name in sorted(wanted.items()):
        found = glob.get(vid, [])
        if len(found) > 1:
            report.errors.append(f"NetBox has {len(found)} global VLANs {vid} (D35)")
        elif found:
            if found[0].name != name:
                renamed.append(f"{vid} {found[0].name!r} (device: {name!r})")
        elif vid in scoped:
            report.errors.append(
                f"VLAN {vid} is in NetBox only in "
                + ", ".join(_scope(v) for v in scoped[vid])
                + ": Diode would create a global one next to it; delete it, VLANs are "
                "global (D35)"
            )
        else:
            new.append(vid)
    if new:
        report.creates.append(f"{len(new)} global VLAN(s): {_vids(new)}")
    if len(wanted) - len(new):
        report.updates.append(
            f"{len(wanted) - len(new)} VLAN(s) already in NetBox, left as they are"
        )
    if renamed:
        report.warnings.append(
            f"{len(renamed)} VLAN name(s) differ from NetBox's, which are kept (D35): "
            + ", ".join(renamed[:MAX_LISTED])
            + _more(renamed)
        )
    check_ports(inp, report)


def verify_vlans(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    wanted = device_vlans(inp)
    if not wanted:
        return []

    def compare() -> list[str]:
        have = _global(reader.vlans(sorted(wanted)))
        return [
            f"VLAN {vid}: {len(have.get(vid, []))} global in NetBox, expected 1"
            for vid in sorted(wanted)
            if len(have.get(vid, [])) != 1
        ]

    return poll(compare, timeout, interval, sleep, clock)


# -- switchports -----------------------------------------------------------


@dataclass(frozen=True)
class PlannedPort:
    interface: str
    #: access, tagged, tagged-all, or NO_MODE to clear it.
    mode: str
    untagged: int | None = None
    tagged: tuple[int, ...] = ()
    #: VLANs the device's config names but the device doesn't have.
    skipped: tuple[int, ...] = ()


@dataclass(frozen=True)
class PortPlan:
    ports: list[PlannedPort] = field(default_factory=list)
    #: Switchports that are neither access nor trunk: left alone.
    undecided: list[str] = field(default_factory=list)


def plan_ports(inp: IngestInput) -> PortPlan:
    if not (_ok(inp, "vlans") and _ok(inp, "switchports")):
        return PortPlan()
    sent = {p.name for p in interfaces.plan(inp)}
    vlans = device_vlans(inp)
    result = PortPlan()
    listed = set()
    for sp in inp.snapshot.get("switchports"):
        if sp.interface not in sent:
            continue
        listed.add(sp.interface)
        if sp.mode is None:
            result.undecided.append(sp.interface)
            continue
        skipped: list[int] = []

        def known(vid: int | None, skipped: list[int] = skipped) -> int | None:
            if vid is None:
                return None
            if vid in vlans:
                return vid
            skipped.append(vid)
            return None

        if sp.mode == "access":
            port = PlannedPort(sp.interface, ACCESS, untagged=known(sp.access_vlan))
        elif sp.all_vlans_allowed:
            port = PlannedPort(sp.interface, TAGGED_ALL, untagged=known(sp.native_vlan))
        else:
            native = known(sp.native_vlan)
            tagged = tuple(
                v
                for v in sorted(set(sp.allowed_vlans or ()))
                if v != sp.native_vlan and known(v) is not None
            )
            port = PlannedPort(sp.interface, TAGGED, untagged=native, tagged=tagged)
        result.ports.append(replace(port, skipped=tuple(skipped)))
    view = inp.interface_view
    for name, record in sorted((view.records if view else {}).items()):
        if record.mode and name in sent and name not in listed:
            result.ports.append(PlannedPort(name, NO_MODE))
    return result


def build_ports(inp: IngestInput) -> list[Any]:
    def device(name: str) -> Any:
        return Device(name=inp.device_for(name), site=_site(inp))  # its stack member's (D44)

    def vlan(vid: int) -> Any:
        return VLAN(vid=vid)

    return [
        Entity(
            interface=Interface(
                name=p.interface,
                device=device(p.interface),
                mode=p.mode,
                untagged_vlan=vlan(p.untagged) if p.untagged is not None else None,
                tagged_vlans=[vlan(v) for v in p.tagged] or None,
            )
        )
        for p in plan_ports(inp).ports
    ]


def check_ports(inp: IngestInput, report: CheckReport) -> None:
    if not _ok(inp, "switchports"):
        status = inp.snapshot.status("switchports")
        report.warnings.append(
            f"switchports weren't collected ({status.value if status else 'missing'}); the "
            "switchport slice is skipped, and interfaces keep their port_mode (D40)"
        )
        return
    plan = plan_ports(inp)
    modes: dict[str, int] = {}
    for p in plan.ports:
        if p.mode:
            modes[p.mode] = modes.get(p.mode, 0) + 1
    if modes:
        report.updates.append(
            "switchports: " + ", ".join(f"{n} {mode}" for mode, n in sorted(modes.items()))
        )
    cleared = [p.interface for p in plan.ports if p.mode == NO_MODE]
    if cleared:
        report.updates.append(
            f"{len(cleared)} interface(s) no longer switchports, mode cleared: "
            + ", ".join(cleared[:MAX_LISTED])
            + _more(cleared)
        )
    if plan.undecided:
        report.warnings.append(
            f"{len(plan.undecided)} switchport(s) are neither access nor trunk and are left as "
            "they are: " + ", ".join(plan.undecided[:MAX_LISTED]) + _more(plan.undecided)
        )
    skipped = [p for p in plan.ports if p.skipped]
    if skipped:
        report.warnings.append(
            f"VLANs the device doesn't have are left off {len(skipped)} interface(s) (D35): "
            + "; ".join(f"{p.interface}: {_vids(list(p.skipped))}" for p in skipped[:MAX_LISTED])
            + _more(skipped)
        )
    empty = [p.interface for p in plan.ports if p.mode == TAGGED and not p.tagged]
    if empty:
        report.warnings.append(
            f"{len(empty)} trunk(s) allow no VLAN the device has; NetBox's tagged VLANs on "
            "them are left as they are: " + ", ".join(empty[:MAX_LISTED]) + _more(empty)
        )


def verify_ports(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    ports = plan_ports(inp).ports
    if not ports:
        return []

    def compare() -> list[str]:
        found = device_interfaces(inp, reader)
        if found is None:
            return [f"device with chassis serial {inp.serial!r} not found"]
        have = {i.name: i for i in found}
        problems = []
        for p in ports:
            r = have.get(p.interface)
            if r is None:
                problems.append(f"interface {p.interface} is missing")
                continue
            if r.mode != (p.mode or None):
                problems.append(f"interface {p.interface} mode is {r.mode!r}, expected {p.mode!r}")
            if p.untagged is not None and r.untagged_vlan != p.untagged:
                problems.append(
                    f"interface {p.interface} untagged VLAN is {r.untagged_vlan}, "
                    f"expected {p.untagged}"
                )
            if p.tagged and set(r.tagged_vlans) != set(p.tagged):
                problems.append(
                    f"interface {p.interface} tagged VLANs are {_vids(list(r.tagged_vlans))}, "
                    f"expected {_vids(list(p.tagged))}"
                )
        return problems

    return poll(compare, timeout, interval, sleep, clock)


# -- formatting --------------------------------------------------------------


def _vids(vids: list[int]) -> str:
    """[1, 2, 3, 5] -> "1-3,5"."""
    ranges: list[list[int]] = []
    for vid in sorted(set(vids)):
        if ranges and ranges[-1][1] == vid - 1:
            ranges[-1][1] = vid
        else:
            ranges.append([vid, vid])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def _more(items: list[Any]) -> str:
    return f" ... and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else ""
