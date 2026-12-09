"""Slice 2: interfaces (D30).

Physical interfaces already exist when this slice runs: NetBox created them
from the device type's templates (D29). They're updated from the device
(enabled, MTU, description) and keep their type. Everything else the device
reports is created:

- port-channels as `lag`; VLAN interfaces, loopbacks, tunnels, NVE and BDI as
  `virtual`; sub-interfaces as `virtual` with their parent;
- FEX ports with the type of the same port on the FEX's own device type,
  whose templates are named as if the FEX stood alone ("Ethernet1/1/3" is
  "Ethernet105/1/3" on the parent);
- any other physical port the template lacks (network-module uplinks, line
  cards, breakouts) as `other`, listed by `check`; the modules slice fixes them.

LAG membership (slice 3, D31) goes in the same requests: each member gets
its port-channel as `lag`, bundled or not (whether a member is bundled right
now is operational, D25). A member that left its port-channel has `lag`
cleared. Only NX-OS reports port-channels; on IOS membership isn't touched.

The `port_mode` custom field gets the mode the device reports (D40): a
switchport's operational mode as printed ("access", "trunk", "fex-fabric",
...; IOS's "static access" as "access"), and "routed" for every interface
that isn't a switchport. NetBox's 802.1Q mode can't say routed or fex-fabric.
A switchport that is down reports no mode, and keeps the one NetBox has.

Not sent: speed and duplex (negotiated, operational: D25), MAC addresses,
VRFs and IPs (slice 4), 802.1Q mode and VLANs (slice 5). Descriptions
follow the device, an empty one included (D27).
"""

import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netboxlabs.diode.sdk.diode.v1 import ingester_pb2 as pb
from netboxlabs.diode.sdk.ingester import CustomFieldValue, Device, Entity, Interface, Site

from netboxsync.diode import TAG
from netboxsync.inputs import IngestInput, device_interfaces
from netboxsync.netbox import PORT_MODE_FIELD, CheckReport, InterfaceRecord, NetBoxReader
from netboxsync.snapshot import GetterStatus

log = logging.getLogger(__name__)

LAG, VIRTUAL, OTHER = "lag", "virtual", "other"

_LOGICAL = re.compile(r"^(port-channel|vlan|loopback|tunnel|nve|bdi)\d", re.IGNORECASE)
#: Reported, but nothing to model.
_SKIPPED = re.compile(r"^null\d", re.IGNORECASE)
#: A FEX port on the parent: Ethernet<fex>/1/<port>; FEX IDs are 100-199.
_FEX_PORT = re.compile(r"^Ethernet(1\d\d)/(\d+/\d+)$")
ROUTED = "routed"
#: Operational modes that mean the device doesn't know the mode right now.
_NO_MODE = {"", "down"}
#: The same mode spelled differently by IOS and NX-OS.
_MODE_NAMES = {"static access": "access"}
#: How many names a warning lists before counting the rest.
MAX_NAMES = 10


@dataclass(frozen=True)
class Planned:
    """One interface as slice 2 will send it."""

    name: str
    #: Sent only for interfaces this slice creates; None keeps NetBox's.
    type: str | None
    enabled: bool
    mtu: int | None
    description: str
    parent: str | None
    #: Why it gets its type: "template", "logical", "sub-interface", "fex", "unknown".
    origin: str
    #: The port-channel it's a member of. None: not a member, or unknown.
    lag: str | None = None
    #: In a LAG in NetBox, but no longer on the device: `lag` is cleared.
    clear_lag: bool = False
    #: For the `port_mode` custom field; None keeps NetBox's (D40).
    port_mode: str | None = None
    #: vPC custom fields (D45); None: not sent.
    vpc_id: int | None = None
    vpc_peer_link: bool | None = None
    vpc_peer_keepalive: bool | None = None


def fex_template_name(template: str, fex_id: int) -> str | None:
    """ "Ethernet1/1/3" on a FEX's own type -> "Ethernet105/1/3" on the parent."""
    m = re.match(r"^Ethernet1/(\d+/\d+)$", template)
    return f"Ethernet{fex_id}/{m.group(1)}" if m else None


def collected(inp: IngestInput) -> bool:
    return inp.snapshot.status("interfaces") is GetterStatus.OK


def lags_collected(inp: IngestInput) -> bool:
    """Port-channels were collected: membership can be set and cleared."""
    return inp.snapshot.status("port_channels") is GetterStatus.OK


def lag_members(inp: IngestInput) -> dict[str, str]:
    """Member interface -> port-channel, from the device; empty when not collected."""
    if not lags_collected(inp):
        return {}
    return {m.interface: pc.name for pc in inp.snapshot.get("port_channels") for m in pc.members}


def port_modes(inp: IngestInput) -> dict[str, str] | None:
    """Interface -> its switchport mode, or None when switchports weren't collected.

    A switchport without a mode right now (down) is left out; an interface
    the list doesn't have isn't a switchport, so it's routed (D40).
    """
    if inp.snapshot.status("switchports") is not GetterStatus.OK:
        return None
    modes: dict[str, str] = {}
    for sp in inp.snapshot.get("switchports"):
        raw = getattr(sp, "oper_mode", None) or sp.mode or ""
        mode = _MODE_NAMES.get(raw.strip().lower(), raw.strip().lower())
        modes[sp.interface] = mode
    return modes


def _port_mode(name: str, modes: dict[str, str] | None) -> str | None:
    if modes is None:
        return None
    if name not in modes:
        return ROUTED
    mode = modes[name]
    return None if mode in _NO_MODE else mode


def plan(inp: IngestInput) -> list[Planned]:
    if not collected(inp):
        return []
    view = inp.interface_view
    templates = view.templates if view else {}
    fex_ports = {name: t for fex in (view.fexes if view else ()) for name, t in fex.ports.items()}
    reported = [i for i in inp.snapshot.get("interfaces") if not _SKIPPED.match(i.name)]
    members = lag_members(inp)
    in_netbox = view.current_lags if view and lags_collected(inp) else {}
    modes = port_modes(inp)

    def vpc_values(name: str) -> tuple[int | None, bool | None, bool | None]:
        from netboxsync import vpc  # vpc uses this module

        return vpc.interface_values(inp, name)

    def kind(name: str) -> tuple[str | None, str]:
        if "." in name:
            return VIRTUAL, "sub-interface"
        if m := _LOGICAL.match(name):
            return (LAG if m.group(1).lower() == "port-channel" else VIRTUAL), "logical"
        if name in fex_ports:
            return fex_ports[name], "fex"
        return OTHER, "unknown"

    planned = []
    for iface in reported:
        if view is None or iface.name in templates:
            # Without NetBox's view (--no-check dry run), nothing is assumed missing.
            type_, origin = None, "template"
        else:
            type_, origin = kind(iface.name)
        planned.append(
            Planned(
                name=iface.name,
                type=type_,
                enabled=iface.enabled,
                mtu=iface.mtu,
                description=iface.description or "",
                parent=iface.name.split(".", 1)[0] if "." in iface.name else None,
                origin=origin,
                lag=members.get(iface.name),
                clear_lag=iface.name in in_netbox and iface.name not in members,
                port_mode=_port_mode(iface.name, modes),
                vpc_id=vpc_values(iface.name)[0],
                vpc_peer_link=vpc_values(iface.name)[1],
                vpc_peer_keepalive=vpc_values(iface.name)[2],
            )
        )
    return planned


def _custom_fields(p: Planned) -> dict[str, Any]:
    from netboxsync import vpc

    fields: dict[str, Any] = vpc.interface_fields(p.vpc_id, p.vpc_peer_link, p.vpc_peer_keepalive)
    if p.port_mode:
        fields[PORT_MODE_FIELD] = CustomFieldValue(text=p.port_mode)
    return fields


def build(inp: IngestInput) -> list[Any]:
    planned = plan(inp)
    df = inp.device_file
    types = {p.name: p.type for p in planned}

    def device(name: str) -> Any:
        # A stack member's port is on that member's device (D44).
        return Device(name=inp.device_for(name), site=Site(name=df.site))

    def parent(name: str) -> Any:
        # Carries the parent's type when this slice creates it too, so the
        # order Diode applies them in doesn't matter (D22).
        return Interface(name=name, device=device(name), type=types.get(name) or None)

    def lag(p: Planned) -> Any:
        if p.lag is not None:
            # Port-channels are the hostname device's, even for members' ports.
            return Interface(name=p.lag, device=device(p.lag), type=LAG)
        # An empty reference tells Diode to clear the field.
        return pb.Interface() if p.clear_lag else None

    return [
        Entity(
            interface=Interface(
                name=p.name,
                device=device(p.name),
                type=p.type,
                enabled=p.enabled,
                mtu=p.mtu,
                description=p.description,
                parent=parent(p.parent) if p.parent else None,
                lag=lag(p),
                tags=[TAG],
                custom_fields=_custom_fields(p) or None,
            )
        )
        for p in planned
    ]


# -- checking --------------------------------------------------------------


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMES])
    return shown + (f" and {len(names) - MAX_NAMES} more" if len(names) > MAX_NAMES else "")


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    status = inp.snapshot.status("interfaces")
    if status is not GetterStatus.OK:
        report.warnings.append(
            f"interfaces weren't collected ({status.value if status else 'missing'}); "
            "the interfaces slice is skipped"
        )
        return
    view = inp.interface_view
    if view is None:
        return
    _check_port_mode_field(reader, report)
    planned = plan(inp)
    type_name = inp.device_type.model if inp.device_type else "its device type"

    for fex in view.fexes:
        if not fex.found:
            ports = [p.name for p in planned if _fex_id(p.name) == fex.fex_id]
            report.warnings.append(
                f"FEX {fex.fex_id} ({fex.model or 'model unknown'}) has no device type in "
                f"NetBox (by part number), so its {len(ports)} ports are created as "
                f"{OTHER!r}; run import-types, or add the model to --local-types"
            )
    unknown = [p.name for p in planned if p.origin == "unknown"]
    unknown_outside_fexes = [
        n for n in unknown if _fex_id(n) not in {f.fex_id for f in view.fexes if not f.found}
    ]
    if unknown_outside_fexes:
        report.warnings.append(
            f"{len(unknown_outside_fexes)} interface(s) aren't in {type_name!r}'s templates and "
            f"will be created as {OTHER!r}: {_names(unknown_outside_fexes)}"
        )
    reported = {p.name for p in planned}
    absent = sorted(n for n in {**view.templates, **view.current} if n not in reported)
    if absent:
        report.warnings.append(
            f"{len(absent)} interface(s) in NetBox (or {type_name!r}'s templates) aren't on "
            f"the device: {_names(absent)}. A name the library spells differently from the "
            "device gives two interfaces; fix it with --local-types"
        )
    retyped = [
        f"{p.name} {view.current[p.name]} -> {p.type}"
        for p in planned
        if p.type is not None and p.name in view.current and view.current[p.name] != p.type
    ]
    if retyped:
        report.updates.append(f"{len(retyped)} interface type(s): {_names(retyped)}")
    created = Counter(p.type for p in planned if p.type is not None and p.name not in view.current)
    if created:
        report.creates.append(
            f"{sum(created.values())} interfaces ("
            + ", ".join(f"{n} {t}" for t, n in sorted(created.items()))
            + ")"
        )
    kept = sum(1 for p in planned if p.type is None)
    if kept:
        report.updates.append(f"{kept} interfaces from the device type (enabled, MTU, description)")
    _check_lags(inp, planned, report)


def _check_port_mode_field(reader: NetBoxReader, report: CheckReport) -> None:
    cf = reader.custom_field(PORT_MODE_FIELD)
    problems = []
    if cf is None:
        problems.append("doesn't exist")
    else:
        if "dcim.interface" not in cf.object_types:
            problems.append("isn't on interfaces")
        if cf.type != "text":
            problems.append(f"is of type {cf.type!r}, not 'text'")
    if problems:
        report.errors.append(
            f"custom field {PORT_MODE_FIELD!r} {', '.join(problems)}: create it in NetBox "
            "(Customization > Custom Fields: object type DCIM > Interface, type Text) (D40)"
        )


def _check_lags(inp: IngestInput, planned: list[Planned], report: CheckReport) -> None:
    status = inp.snapshot.status("port_channels")
    if "port_channels" not in inp.driver.getters:
        return  # IOS: no port-channel getter; membership isn't touched (D31)
    if status is not GetterStatus.OK:
        report.warnings.append(
            f"port-channels weren't collected ({status.value if status else 'missing'}); "
            "LAG membership isn't changed"
        )
        return
    names = {p.name for p in planned}
    channels = inp.snapshot.get("port_channels")
    missing_channels = sorted(pc.name for pc in channels if pc.name not in names)
    if missing_channels:
        report.warnings.append(
            f"port-channel(s) not among the device's interfaces, created from the member "
            f"reference: {_names(missing_channels)}"
        )
    missing_members = sorted(
        m.interface for pc in channels for m in pc.members if m.interface not in names
    )
    if missing_members:
        report.warnings.append(
            f"LAG member(s) not among the device's interfaces, skipped: {_names(missing_members)}"
        )
    joined = [p for p in planned if p.lag is not None]
    if joined:
        by_lag: dict[str, list[str]] = {}
        for p in joined:
            by_lag.setdefault(p.lag or "", []).append(p.name)
        report.updates.append(
            f"{len(joined)} LAG member(s): "
            + "; ".join(f"{lag}: {', '.join(m)}" for lag, m in sorted(by_lag.items()))
        )
    left = [p.name for p in planned if p.clear_lag]
    if left:
        report.updates.append(f"{len(left)} interface(s) leave their LAG: {_names(left)}")


def _fex_id(name: str) -> int | None:
    m = _FEX_PORT.match(name)
    return int(m.group(1)) if m else None


# -- verifying -------------------------------------------------------------


def _differences(planned: list[Planned], found: list[InterfaceRecord]) -> list[str]:
    have = {i.name: i for i in found}
    problems = []
    for p in planned:
        i = have.get(p.name)
        if i is None:
            problems.append(f"interface {p.name!r} is missing")
            continue
        expected: dict[str, Any] = {"enabled": p.enabled, "description": p.description}
        if p.mtu is not None:
            expected["mtu"] = p.mtu
        if p.type is not None:
            expected["type"] = p.type
        if p.parent is not None:
            expected["parent"] = p.parent
        if p.lag is not None or p.clear_lag:
            expected["lag"] = p.lag
        if p.port_mode is not None:
            expected["port_mode"] = p.port_mode
        if p.vpc_id is not None:
            expected["vpc_id"] = p.vpc_id
        if p.vpc_peer_link is not None:
            expected["vpc_peer_link"] = p.vpc_peer_link
        if p.vpc_peer_keepalive is not None:
            expected["vpc_peer_keepalive"] = p.vpc_peer_keepalive
        for key, want in expected.items():
            if getattr(i, key) != want:
                problems.append(
                    f"interface {p.name!r} {key} is {getattr(i, key)!r}, expected {want!r}"
                )
    return problems


def verify(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Read the interfaces back until they match, or `timeout`; returns what doesn't."""
    planned = plan(inp)
    if not planned:
        return []
    deadline = clock() + timeout
    while True:
        found = device_interfaces(inp, reader)
        if found is None:
            problems = [f"device with chassis serial {inp.serial!r} not found"]
        else:
            problems = _differences(planned, found)
        if not problems or clock() >= deadline:
            return problems
        log.debug("interfaces not applied yet: %d differences", len(problems))
        sleep(interval)
