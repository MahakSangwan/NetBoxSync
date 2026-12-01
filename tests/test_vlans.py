"""Slice 5: VLANs at the site, and switchports (D35)."""

from typing import Any

from netsdk.cisco.ios import IOSVLAN
from netsdk.cisco.nxos import NXOSVLAN, NXOSInterface, NXOSSwitchport

from netboxsync import vlans
from netboxsync.inputs import IngestInput, InterfaceView
from netboxsync.netbox import CheckReport, InterfaceRecord, VLANRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, FakeNetBox
from tests.test_snapshot import make_snapshot


def vlan(vid: int, name: str | None = None) -> NXOSVLAN:
    return NXOSVLAN(vlan_id=vid, name=name, active=True, interfaces=(), status="active")


def port(name: str, mode: str | None, **kw: Any) -> NXOSSwitchport:
    return NXOSSwitchport(interface=name, mode=mode, all_vlans_allowed=False, **kw)


IFACES = [
    NXOSInterface(name=n, enabled=True, oper_up=True)
    for n in ("Ethernet1/1", "Ethernet1/2", "Ethernet1/3", "Ethernet1/4", "Ethernet1/5")
]
VLANS = [vlan(1, "default"), vlan(10, "USERS"), vlan(20, "VOICE"), vlan(30)]
PORTS = [
    port("Ethernet1/1", "access", access_vlan=10),
    port("Ethernet1/2", "trunk", native_vlan=1, allowed_vlans=(1, 10, 20, 99)),
    NXOSSwitchport(interface="Ethernet1/3", mode="trunk", native_vlan=1, all_vlans_allowed=True),
    port("Ethernet1/4", None),  # e.g. fex-fabric
    port("Ethernet1/5", "access", access_vlan=77),  # VLAN 77 doesn't exist on the device
]


def ok(getter: str, data: list[Any]) -> GetterResult:
    return GetterResult(status=GetterStatus.OK, data=dump_result("cisco-nxos", getter, data))


def snapshot(**getters: GetterResult) -> Snapshot:
    return make_snapshot(
        interfaces=ok("interfaces", IFACES),
        vlans=getters.get("vlans", ok("vlans", VLANS)),
        switchports=getters.get("switchports", ok("switchports", PORTS)),
    )


def make_input(
    snap: Snapshot | None = None,
    known: list[VLANRecord] | None = None,
    records: list[InterfaceRecord] | None = None,
) -> IngestInput:
    view = InterfaceView(
        templates={i.name: "10gbase-x-sfpp" for i in IFACES},
        records={r.name: r for r in records or []},
    )
    return IngestInput(
        device_file(),
        snap or snapshot(),
        interface_view=view,
        vlans=tuple(known or []),
    )


def iface(name: str, mode: str | None = None, **kw: Any) -> InterfaceRecord:
    return InterfaceRecord(1, name, "10gbase-x-sfpp", True, None, "", None, mode=mode, **kw)


# -- VLANs -------------------------------------------------------------------


def test_device_vlans_get_cisco_default_names() -> None:
    assert vlans.device_vlans(make_input()) == {
        1: "default",
        10: "USERS",
        20: "VOICE",
        30: "VLAN0030",
    }


def test_ios_reserved_vlans_are_left_out() -> None:
    snap = make_snapshot(vlans=ok("vlans", [vlan(10, "USERS"), vlan(1002, "fddi-default")]))
    ios_vlans = [
        IOSVLAN(vlan_id=v, name=n, active=True, interfaces=(), status="active")
        for v, n in ((10, "USERS"), (1002, "fddi-default"))
    ]
    data = GetterResult(status=GetterStatus.OK, data=dump_result("cisco-ios", "vlans", ios_vlans))
    ios = make_snapshot(vlans=data).model_copy(update={"driver": "cisco-ios"})
    assert vlans.device_vlans(IngestInput(device_file(), ios)) == {10: "USERS"}
    assert 1002 in vlans.device_vlans(IngestInput(device_file(), snap))  # NX-OS: kept


def test_only_missing_vlans_are_sent() -> None:
    inp = make_input(known=[VLANRecord(5, 10, "Users", None), VLANRecord(6, 1, "x", None)])
    sent = [e.vlan for e in vlans.build_vlans(inp)]
    assert [(v.vid, v.name) for v in sent] == [(20, "VOICE"), (30, "VLAN0030")]
    assert not sent[0].HasField("site")  # global (D35)
    assert not sent[0].tags  # shared by every device, not ours


def test_a_vlan_at_a_site_or_in_a_group_is_not_the_global_one() -> None:
    inp = make_input(
        known=[VLANRecord(5, 10, "USERS", None, site="NYC-DC01"), VLANRecord(6, 20, "V", "g")]
    )
    assert [e.vlan.vid for e in vlans.build_vlans(inp)] == [1, 10, 20, 30]


def check(inp: IngestInput) -> CheckReport:
    report = CheckReport()
    vlans.check_vlans(inp, FakeNetBox(NETBOX.objects), report)
    return report


def test_check_keeps_netbox_names_with_a_warning() -> None:
    report = check(make_input(known=[VLANRecord(5, 10, "Users", None)]))
    assert report.ok
    assert "3 global VLAN(s): 1,20,30" in report.creates
    assert "1 VLAN(s) already in NetBox, left as they are" in report.updates
    assert (
        "1 VLAN name(s) differ from NetBox's, which are kept (D35): 10 'Users' (device: 'USERS')"
    ) in report.warnings


def test_check_refuses_a_vlan_only_in_a_group_or_at_a_site() -> None:
    report = check(
        make_input(
            known=[
                VLANRecord(5, 10, "USERS", "campus"),
                VLANRecord(6, 10, "USERS", None, site="NYC-DC01"),
                VLANRecord(7, 20, "VOICE", None),
                VLANRecord(8, 20, "VOICE", None, site="NYC-DC01"),
            ]
        )
    )
    assert report.errors == [
        "VLAN 10 is in NetBox only in group 'campus', site 'NYC-DC01': Diode would create a "
        "global one next to it; delete it, VLANs are global (D35)"
    ]  # 20 has a global one too, which is used


def test_check_refuses_two_vlans_with_one_vid() -> None:
    two = [VLANRecord(5, 10, "USERS", None), VLANRecord(6, 10, "USERS", None)]
    assert "NetBox has 2 global VLANs 10 (D35)" in check(make_input(known=two)).errors


def test_no_vlans_skips_both_slices() -> None:
    failed = GetterResult(status=GetterStatus.ERROR, error_type="X", error="boom")
    inp = make_input(snapshot(vlans=failed))
    assert vlans.build_vlans(inp) == []
    assert vlans.build_ports(inp) == []
    assert check(inp).warnings == [
        "VLANs weren't collected (error); the VLAN and switchport slices are skipped"
    ]


def test_verify_vlans() -> None:
    reader = FakeNetBox(NETBOX.objects)
    reader.vlan_list = [VLANRecord(n, vid, "", None) for n, vid in enumerate((1, 10, 20))]
    reader.vlan_list.append(VLANRecord(9, 30, "", None, site="NYC-DC01"))
    assert vlans.verify_vlans(make_input(), reader, timeout=0) == [
        "VLAN 30: 0 global in NetBox, expected 1"
    ]


# -- switchports -------------------------------------------------------------


def test_plan_ports() -> None:
    plan = vlans.plan_ports(make_input())
    assert [(p.interface, p.mode, p.untagged, p.tagged, p.skipped) for p in plan.ports] == [
        ("Ethernet1/1", "access", 10, (), ()),
        ("Ethernet1/2", "tagged", 1, (10, 20), (99,)),
        ("Ethernet1/3", "tagged-all", 1, (), ()),
        ("Ethernet1/5", "access", None, (), (77,)),
    ]
    assert plan.undecided == ["Ethernet1/4"]


def test_an_interface_no_longer_a_switchport_has_its_mode_cleared() -> None:
    ports = [p for p in PORTS if p.interface != "Ethernet1/1"]
    inp = make_input(
        snapshot(switchports=ok("switchports", ports)),
        records=[iface("Ethernet1/1", "access", untagged_vlan=10), iface("Ethernet1/2")],
    )
    cleared = [p for p in vlans.plan_ports(inp).ports if p.mode == vlans.NO_MODE]
    assert [p.interface for p in cleared] == ["Ethernet1/1"]
    [entity] = [e.interface for e in vlans.build_ports(inp) if e.interface.name == "Ethernet1/1"]
    assert entity.HasField("mode")
    assert entity.mode == ""


def test_port_entities() -> None:
    entities = {e.interface.name: e.interface for e in vlans.build_ports(make_input())}
    trunk = entities["Ethernet1/2"]
    assert trunk.mode == "tagged"
    assert trunk.untagged_vlan.vid == 1
    assert not trunk.untagged_vlan.HasField("site")
    assert [v.vid for v in trunk.tagged_vlans] == [10, 20]
    assert not trunk.tags
    assert not entities["Ethernet1/3"].tagged_vlans
    assert not entities["Ethernet1/5"].HasField("untagged_vlan")


def test_check_ports() -> None:
    report = check(
        make_input(known=[VLANRecord(n, v, "", None) for n, v in enumerate((1, 10, 20, 30))])
    )
    assert "switchports: 2 access, 1 tagged, 1 tagged-all" in report.updates
    assert (
        "1 switchport(s) are neither access nor trunk and are left as they are: Ethernet1/4"
    ) in report.warnings
    assert (
        "VLANs the device doesn't have are left off 2 interface(s) (D35): "
        "Ethernet1/2: 99; Ethernet1/5: 77"
    ) in report.warnings


def test_check_warns_about_a_trunk_with_nothing_left() -> None:
    ports = [port("Ethernet1/2", "trunk", native_vlan=1, allowed_vlans=(1, 98, 99))]
    report = check(make_input(snapshot(switchports=ok("switchports", ports))))
    assert (
        "1 trunk(s) allow no VLAN the device has; NetBox's tagged VLANs on them are left as "
        "they are: Ethernet1/2"
    ) in report.warnings
    assert "Ethernet1/2: 98-99" in " ".join(report.warnings)


def test_verify_ports() -> None:
    inp = make_input()
    found = [
        iface("Ethernet1/1", "access", untagged_vlan=10),
        iface("Ethernet1/2", "tagged", untagged_vlan=1, tagged_vlans=(10,)),
        iface("Ethernet1/3", "tagged-all", untagged_vlan=1),
        iface("Ethernet1/5", None),
    ]
    reader = FakeNetBox(NETBOX.objects, devices=[record()], interfaces={100: found})
    assert vlans.verify_ports(inp, reader, timeout=0) == [
        "interface Ethernet1/2 tagged VLANs are 10, expected 10,20",
        "interface Ethernet1/5 mode is None, expected 'access'",
    ]
