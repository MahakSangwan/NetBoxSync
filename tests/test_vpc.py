"""vPC as custom fields (D45)."""

from dataclasses import replace
from ipaddress import IPv4Address
from typing import Any

from netsdk.cisco.nxos import NXOSVPC, NXOSVPCPeerKeepalive, NXOSVPCPeerLink, NXOSVPCStatus

from netboxsync import devices, ingest, interfaces, vpc
from netboxsync.netbox import CheckReport, CustomFieldRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_cables import SW2, SW2_PORTS, nb, port, reader
from tests.test_interfaces import DEVICE_INTERFACES, iface, port_channel, snapshot

KEEPALIVE = NXOSVPCPeerKeepalive(
    destination=IPv4Address("192.0.2.2"),
    vrf="management",
    send_interface="mgmt0",
    receive_interface="mgmt0",
)
STATUS = NXOSVPCStatus(
    domain_id=10,
    role="primary",
    peer_ok=True,
    peer_status="peer-ok",
    keepalive_alive=True,
    keepalive_status="peer-alive",
    peer_link=NXOSVPCPeerLink(port_channel="port-channel1", up=True),
    vpcs=(NXOSVPC(vpc_id=20, port_channel="port-channel10", up=True),),
    peer_keepalive=KEEPALIVE,
)
FIELDS = [
    CustomFieldRecord("vpc_domain", frozenset({"dcim.device"}), "integer", False),
    CustomFieldRecord("vpc_peer", frozenset({"dcim.device"}), "object", False),
    CustomFieldRecord("vpc_id", frozenset({"dcim.interface"}), "integer", False),
    CustomFieldRecord("vpc_peer_link", frozenset({"dcim.interface"}), "boolean", False),
    CustomFieldRecord("vpc_peer_keepalive", frozenset({"dcim.interface"}), "boolean", False),
]


def ok(getter: str, data: Any) -> GetterResult:
    return GetterResult(status=GetterStatus.OK, data=dump_result("cisco-nxos", getter, data))


def vpc_snapshot(status: NXOSVPCStatus | None = STATUS, *neighbours: Any) -> Snapshot:
    extra: dict[str, GetterResult] = {
        "neighbors": ok(
            "neighbors",
            list(neighbours)
            or [
                nb("Ethernet1/49/1", "SW2(FDO1)", "Eth1/49"),  # a peer-link member
            ],
        )
    }
    if status is not None:
        extra["vpc_status"] = ok("vpc_status", status)
    snap = snapshot(
        [*DEVICE_INTERFACES, iface("port-channel1")],
        channels=[
            port_channel("port-channel10"),
            port_channel("port-channel1", "Ethernet1/49/1"),
        ],
    )
    snap.getters.update(extra)
    return snap


def resolved(
    snap: Snapshot | None = None, in_run: tuple[str, ...] = (), **kw: Any
) -> tuple[Any, Any]:
    r = reader(**kw)
    r.custom_fields = [*r.custom_fields, *FIELDS]
    return ingest.resolve(device_file(), snap or vpc_snapshot(), r, in_run=in_run), r


def test_the_vpc_and_the_peer_link_are_on_their_port_channels() -> None:
    inp, _ = resolved()
    entities = {e.interface.name: e.interface for e in interfaces.build(inp)}
    pc10, pc1 = entities["port-channel10"], entities["port-channel1"]
    assert pc10.custom_fields["vpc_id"].integer == 20
    assert pc10.custom_fields["vpc_peer_link"].boolean is False
    assert pc1.custom_fields["vpc_peer_link"].boolean is True
    assert "vpc_id" not in pc1.custom_fields
    # Not on the members of the vPC's port-channel (Mahak).
    assert "vpc_id" not in entities["Ethernet1/1"].custom_fields


def test_the_domain_is_on_the_device() -> None:
    inp, _ = resolved()
    [entity] = devices.build(inp)
    assert entity.device.custom_fields["vpc_domain"].integer == 10
    assert entity.device.custom_fields["chassis_serial"].text  # still there
    assert devices.expected(inp)["vpc_domain"] == 10


def test_the_peer_is_the_peer_links_neighbour() -> None:
    inp, r = resolved()
    assert vpc.peer(inp) == (SW2.name, SW2.site)
    [entity] = vpc.build_peer(inp)
    d = entity.device
    assert d.name == "sw1.example.net"
    ref = d.custom_fields["vpc_peer"].object
    assert (ref.device.name, ref.device.site.name) == (SW2.name, SW2.site)
    report = CheckReport()
    vpc.check(inp, r, report)
    assert report.ok, report.errors
    assert "vPC domain 10: peer-link port-channel1, 1 vPC(s) (D45)" in report.updates
    assert f"vPC peer: {SW2.name}" in report.updates


def test_a_peer_netbox_doesnt_have_is_its_placeholder() -> None:
    inp, _ = resolved(others=[])
    assert vpc.peer(inp) == ("SW2", "NYC-DC01")  # created by the placeholders slice


def test_a_peer_in_the_same_run_is_set_next_time() -> None:
    inp, r = resolved(others=[], in_run=("sw2.example.net",))
    assert vpc.peer(inp) is None
    report = CheckReport()
    vpc.check(inp, r, report)
    assert report.warnings[0].startswith("vPC peer not found")


def test_the_fields_must_exist() -> None:
    inp, r = resolved()
    r.custom_fields = [f for f in r.custom_fields if f.name != "vpc_peer_link"]
    report = CheckReport()
    vpc.check(inp, r, report)
    assert report.errors == [
        "custom field 'vpc_peer_link' is missing or not boolean on dcim.interface: create it in "
        "NetBox (Customization > Custom Fields: object type DCIM > Interface, type Boolean) (D45)"
    ]


def test_without_vpc_nothing_is_sent() -> None:
    inp, r = resolved(vpc_snapshot(None))
    entities = {e.interface.name: e.interface for e in interfaces.build(inp)}
    assert "vpc_peer_link" not in entities["port-channel10"].custom_fields
    assert "vpc_domain" not in devices.build(inp)[0].device.custom_fields
    assert vpc.build_peer(inp) == []
    report = CheckReport()
    vpc.check(inp, r, report)
    assert (report.errors, report.updates) == ([], [])


def test_the_fields_are_read_back() -> None:
    inp, r = resolved()
    planned = {p.name: p for p in interfaces.plan(inp)}
    records = [
        port(100, "port-channel10", vpc_id=20, vpc_peer_link=False, vpc_peer_keepalive=False),
        port(100, "port-channel1", vpc_peer_link=False),  # wrong
    ]
    problems = interfaces._differences(
        [planned["port-channel10"], planned["port-channel1"]],
        [replace(rec, type=planned[rec.name].type or rec.type) for rec in records],
    )
    assert "interface 'port-channel1' vpc_peer_link is False, expected True" in problems
    assert not any("port-channel10' vpc" in p for p in problems)
    r.device_list[0] = replace(r.device_list[0], vpc_peer=SW2.name)
    assert vpc.verify_peer(inp, r, timeout=0) == []


def test_the_keepalive_is_marked_on_its_receive_interface() -> None:
    inp, r = resolved()
    entities = {e.interface.name: e.interface for e in interfaces.build(inp)}
    assert entities["mgmt0"].custom_fields["vpc_peer_keepalive"].boolean is True
    assert entities["Ethernet1/1"].custom_fields["vpc_peer_keepalive"].boolean is False
    assert entities["port-channel1"].custom_fields["vpc_peer_keepalive"].boolean is False
    report = CheckReport()
    vpc.check(inp, r, report)
    assert "vPC peer-keepalive: received on mgmt0 (D46)" in report.updates
    assert not report.errors


def _down(**changes: Any) -> NXOSVPCStatus:
    return STATUS.model_copy(update=changes)


def test_a_keepalive_that_is_down_leaves_netbox_as_it_is() -> None:
    inp, r = resolved(vpc_snapshot(_down(keepalive_alive=False, keepalive_status="peer-not-alive")))
    for e in interfaces.build(inp):
        assert "vpc_peer_keepalive" not in e.interface.custom_fields
    report = CheckReport()
    vpc.check(inp, r, report)
    assert (
        "vPC peer-keepalive to 192.0.2.2 is 'peer-not-alive': "
        "vpc_peer_keepalive left as it is in NetBox (D46)"
    ) in report.warnings


def test_no_receive_interface_or_none_configured_sends_nothing() -> None:
    no_interface = KEEPALIVE.model_copy(update={"receive_interface": None})
    for status in (_down(peer_keepalive=no_interface), _down(peer_keepalive=None)):
        inp, r = resolved(vpc_snapshot(status))
        assert vpc.keepalive_interface(inp) is None
        for e in interfaces.build(inp):
            assert "vpc_peer_keepalive" not in e.interface.custom_fields
        report = CheckReport()
        vpc.check(inp, r, report)
        assert any("peer-keepalive" in w for w in report.warnings)


def test_a_receive_interface_the_device_does_not_list_is_warned_about() -> None:
    elsewhere = KEEPALIVE.model_copy(update={"receive_interface": "Ethernet1/48"})
    inp, r = resolved(vpc_snapshot(_down(peer_keepalive=elsewhere)))
    report = CheckReport()
    vpc.check(inp, r, report)
    assert any("'Ethernet1/48', which isn't among" in w for w in report.warnings)


def test_the_keepalive_field_is_read_back() -> None:
    inp, _ = resolved()
    planned = {p.name: p for p in interfaces.plan(inp)}
    rec = port(100, "mgmt0", vpc_peer_keepalive=False)
    problems = interfaces._differences(
        [planned["mgmt0"]], [replace(rec, type=planned["mgmt0"].type or rec.type)]
    )
    assert "interface 'mgmt0' vpc_peer_keepalive is False, expected True" in problems


_ = SW2_PORTS
