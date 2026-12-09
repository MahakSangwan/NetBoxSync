"""vPC as custom fields (D45).

NetBox 4.6 has no MLAG or vPC model, and a virtual chassis shares a control
plane, which vPC peers don't. So, written through Diode like `port_mode` (D40):

- on the device, `vpc_domain` (integer) and `vpc_peer` (object: the peer
  device, found from the CDP/LLDP neighbour on the peer-link's ports);
- on the interface a vPC is configured on (a port-channel, or a port),
  `vpc_id` (integer); not on a port-channel's members (Mahak);
- on every port-channel, `vpc_peer_link` (boolean): true on the peer-link;
- on every interface, `vpc_peer_keepalive` (boolean): true on the one the
  peer-keepalive is received on, sent only while the keepalive is alive (D46).

Health, consistency and role are left out: they change with the state of the
pair (D25). Priority comes once the SDK collects it (Mahak).
"""

import time
from collections.abc import Callable
from typing import Any

from netboxlabs.diode.sdk.diode.v1 import ingester_pb2 as pb
from netboxlabs.diode.sdk.ingester import CustomFieldValue, Device, Entity, Site

from netboxsync import cables, interfaces
from netboxsync.addresses import poll
from netboxsync.inputs import IngestInput
from netboxsync.netbox import (
    CHASSIS_SERIAL_FIELD,
    VPC_DOMAIN_FIELD,
    VPC_ID_FIELD,
    VPC_PEER_FIELD,
    VPC_PEER_KEEPALIVE_FIELD,
    VPC_PEER_LINK_FIELD,
    CheckReport,
    NetBoxReader,
)
from netboxsync.snapshot import GetterStatus

#: name -> (object type, NetBox's type name, how to create it).
FIELDS = {
    VPC_DOMAIN_FIELD: ("dcim.device", "integer", "object type Device, type Integer"),
    VPC_PEER_FIELD: (
        "dcim.device",
        "object",
        "object type Device, type Object, related object type Device",
    ),
    VPC_ID_FIELD: ("dcim.interface", "integer", "object type DCIM > Interface, type Integer"),
    VPC_PEER_LINK_FIELD: (
        "dcim.interface",
        "boolean",
        "object type DCIM > Interface, type Boolean",
    ),
    VPC_PEER_KEEPALIVE_FIELD: (
        "dcim.interface",
        "boolean",
        "object type DCIM > Interface, type Boolean",
    ),
}


def status(inp: IngestInput) -> Any:
    """The vPC domain, or None (no vPC, not NX-OS, not collected)."""
    if inp.snapshot.status("vpc_status") is not GetterStatus.OK:
        return None
    return inp.snapshot.get("vpc_status")


def _is_port_channel(name: str) -> bool:
    return name.lower().startswith("port-channel")


def keepalive_interface(inp: IngestInput) -> str | None:
    """The interface the peer-keepalive is received on, while it's alive.

    None: no vPC, no keepalive configured, keepalive down, or no interface
    printed. Then `vpc_peer_keepalive` isn't sent and NetBox keeps what it
    had: an outage doesn't wipe the marking (D46).
    """
    st = status(inp)
    if st is None or not st.keepalive_alive or st.peer_keepalive is None:
        return None
    return st.peer_keepalive.receive_interface or None


def interface_values(inp: IngestInput, name: str) -> tuple[int | None, bool | None, bool | None]:
    """(vpc_id, vpc_peer_link, vpc_peer_keepalive) to send for an interface;
    None: not sent."""
    st = status(inp)
    if st is None:
        return None, None, None
    vpc_id = next((v.vpc_id for v in st.vpcs if v.port_channel == name), None)
    peer_link = st.peer_link.port_channel if st.peer_link else None
    keepalive = keepalive_interface(inp)
    return (
        vpc_id,
        (name == peer_link) if _is_port_channel(name) else None,
        (name == keepalive) if keepalive is not None else None,
    )


def interface_fields(
    vpc_id: int | None, peer_link: bool | None, keepalive: bool | None = None
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if vpc_id is not None:
        fields[VPC_ID_FIELD] = CustomFieldValue(integer=vpc_id)
    if peer_link is not None:
        fields[VPC_PEER_LINK_FIELD] = CustomFieldValue(boolean=peer_link)
    if keepalive is not None:
        fields[VPC_PEER_KEEPALIVE_FIELD] = CustomFieldValue(boolean=keepalive)
    return fields


def device_fields(inp: IngestInput) -> dict[str, Any]:
    st = status(inp)
    return {VPC_DOMAIN_FIELD: CustomFieldValue(integer=st.domain_id)} if st is not None else {}


def peer(inp: IngestInput) -> tuple[str, str | None] | None:
    """The peer switch (its NetBox name and site): the one neighbour the
    peer-link's member ports see, cabled or about to be (D41)."""
    st = status(inp)
    if st is None or st.peer_link is None:
        return None
    members = {
        m for m, pc in interfaces.lag_members(inp).items() if pc == st.peer_link.port_channel
    }
    plan = cables.plan(inp)
    seen = {
        (link.device, link.site) for link in [*plan.links, *plan.agreeing] if link.local in members
    }
    return seen.pop() if len(seen) == 1 else None


def check(inp: IngestInput, reader: NetBoxReader, report: CheckReport) -> None:
    st = status(inp)
    if st is None:
        return
    for name, (object_type, type_, how) in FIELDS.items():
        cf = reader.custom_field(name)
        if cf is None or object_type not in cf.object_types or cf.type != type_:
            report.errors.append(
                f"custom field {name!r} is missing or not {type_} on {object_type}: create it "
                f"in NetBox (Customization > Custom Fields: {how}) (D45)"
            )
    peer_link = st.peer_link.port_channel if st.peer_link else "none"
    report.updates.append(
        f"vPC domain {st.domain_id}: peer-link {peer_link}, {len(st.vpcs)} vPC(s) (D45)"
    )
    _check_keepalive(inp, st, report)
    found = peer(inp)
    if found is not None:
        report.updates.append(f"vPC peer: {found[0]}")
    elif st.peer_link is not None:
        report.warnings.append(
            f"vPC peer not found: no single neighbour in NetBox on the peer-link "
            f"{st.peer_link.port_channel}'s ports; vpc_peer is set once it's there (D45)"
        )


def _check_keepalive(inp: IngestInput, st: Any, report: CheckReport) -> None:
    ka = st.peer_keepalive
    if ka is None:
        report.warnings.append("vPC peer-keepalive: no destination configured (D46)")
        return
    if not st.keepalive_alive:
        report.warnings.append(
            f"vPC peer-keepalive to {ka.destination} is {st.keepalive_status!r}: "
            "vpc_peer_keepalive left as it is in NetBox (D46)"
        )
        return
    name = ka.receive_interface
    if not name:
        report.warnings.append(
            f"vPC peer-keepalive to {ka.destination}: no receive interface shown; "
            "vpc_peer_keepalive left as it is in NetBox (D46)"
        )
        return
    reported = (
        {i.name for i in inp.snapshot.get("interfaces")} if interfaces.collected(inp) else set()
    )
    if name not in reported:
        report.warnings.append(
            f"vPC peer-keepalive is received on {name!r}, which isn't among the device's "
            "interfaces: nothing marked (D46)"
        )
        return
    report.updates.append(f"vPC peer-keepalive: received on {name} (D46)")


def build_peer(inp: IngestInput) -> list[Any]:
    found = peer(inp)
    if found is None:
        return []
    name, site = found
    ref = pb.CustomFieldObjectReference(device=Device(name=name, site=Site(name=site)))
    return [
        Entity(
            device=Device(
                name=inp.facts.hostname,
                site=Site(name=inp.device_file.site),
                custom_fields={
                    VPC_PEER_FIELD: CustomFieldValue(object=ref),
                    # Sent too, so Diode finds this very device (D18).
                    CHASSIS_SERIAL_FIELD: CustomFieldValue(text=inp.serial),
                },
            )
        )
    ]


def verify_peer(
    inp: IngestInput,
    reader: NetBoxReader,
    *,
    timeout: float = 60.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    found = peer(inp)
    if found is None:
        return []

    def compare() -> list[str]:
        device = reader.devices(chassis_serial=inp.serial)
        have = device[0].vpc_peer if len(device) == 1 else None
        return [] if have == found[0] else [f"vpc_peer is {have!r}, expected {found[0]!r}"]

    return poll(compare, timeout, interval, sleep, clock)
