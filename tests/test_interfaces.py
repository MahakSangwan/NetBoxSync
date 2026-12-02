"""Slice 2: interfaces (D30)."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

from netsdk.cisco.ios import IOSSwitchport
from netsdk.cisco.nxos import (
    NXOSFEX,
    NXOSInterface,
    NXOSPortChannel,
    NXOSPortChannelMember,
    NXOSSwitchport,
)

from netboxsync import ingest, interfaces
from netboxsync.inputs import FEXType, IngestInput
from netboxsync.netbox import CheckReport, DeviceTypeRecord, InterfaceRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, NEXUS, FakeNetBox
from tests.test_snapshot import make_snapshot

#: Interface templates of NEXUS (id 50), as import-types leaves them.
TEMPLATES = {
    "mgmt0": "1000base-t",
    "Ethernet1/1": "25gbase-x-sfp28",
    "Ethernet1/2": "25gbase-x-sfp28",
}

FEX_TYPE = DeviceTypeRecord(
    70, "N2K-C2248TP-1GE", "Cisco", 1.0, True, part_number="N2K-C2248TP-1GE"
)
FEX_TEMPLATES = {"Ethernet1/1/1": "1000base-t", "Ethernet1/1/2": "1000base-t", "Fan 1": "other"}


def iface(name: str, **kw: Any) -> NXOSInterface:
    values: dict[str, Any] = {"name": name, "enabled": True, "oper_up": True}
    values.update(kw)
    return NXOSInterface(**values)


DEVICE_INTERFACES = [
    iface("mgmt0", mtu=1500, description="oob"),
    iface("Ethernet1/1", description="uplink", mtu=9216),
    iface("Ethernet1/2", enabled=False),
    iface("Ethernet1/49/1"),  # breakout: not in the template
    iface("Ethernet1/1.100", description="sub"),
    iface("port-channel10", mtu=9216),
    iface("port-channel10.20"),
    iface("Vlan10", description="users"),
    iface("loopback0"),
    iface("nve1"),
    iface("Ethernet105/1/1"),
    iface("Ethernet105/1/2", description="server"),
    iface("Ethernet105/1/48"),  # not in the FEX type's templates
    iface("Null0"),
]


def fex(fex_id: int = 105, model: str | None = "N2K-C2248TP-1GE") -> NXOSFEX:
    return NXOSFEX(fex_id=fex_id, model=model, online=True, state="Online")


def port_channel(name: str = "port-channel10", *members: str) -> NXOSPortChannel:
    return NXOSPortChannel(
        name=name,
        oper_up=True,
        group=int(name.removeprefix("port-channel")),
        status="SU",
        members=tuple(
            # Ethernet1/2 is suspended: still a member, as configured.
            NXOSPortChannelMember(interface=m, bundled=m != "Ethernet1/2", status="P")
            for m in members or ("Ethernet1/1", "Ethernet1/2")
        ),
    )


def snapshot(
    ifaces: list[NXOSInterface] | None = None,
    fexes: list[NXOSFEX] | None = None,
    channels: list[NXOSPortChannel] | None = None,
    **extra: GetterResult,
) -> Snapshot:
    getters = {
        "port_channels": GetterResult(
            status=GetterStatus.OK,
            data=dump_result(
                "cisco-nxos",
                "port_channels",
                channels if channels is not None else [port_channel()],
            ),
        ),
        "interfaces": GetterResult(
            status=GetterStatus.OK,
            data=dump_result("cisco-nxos", "interfaces", ifaces or DEVICE_INTERFACES),
        ),
        "fexes": GetterResult(
            status=GetterStatus.OK, data=dump_result("cisco-nxos", "fexes", fexes or [fex()])
        ),
    }
    getters.update(extra)
    return make_snapshot(**getters)


def netbox(**kw: Any) -> FakeNetBox:
    values: dict[str, Any] = {
        "device_types": [NEXUS, FEX_TYPE],
        "templates": {50: TEMPLATES, 70: FEX_TEMPLATES},
    }
    values.update(kw)
    return FakeNetBox(NETBOX.objects, **values)


def resolved(snap: Snapshot | None = None, reader: FakeNetBox | None = None) -> IngestInput:
    return ingest.resolve(device_file(), snap or snapshot(), reader or netbox())


def planned() -> dict[str, interfaces.Planned]:
    return {p.name: p for p in interfaces.plan(resolved())}


def run_check(inp: IngestInput) -> CheckReport:
    report = CheckReport()
    interfaces.check(inp, netbox(), report)
    return report


# -- NetBox's view -------------------------------------------------------------


def test_view_has_the_templates_and_the_fex_ports() -> None:
    view = resolved().interface_view
    assert view is not None
    assert dict(view.templates) == TEMPLATES
    assert dict(view.current) == {}
    assert view.fexes == (
        FEXType(
            105,
            "N2K-C2248TP-1GE",
            found=True,
            ports={"Ethernet105/1/1": "1000base-t", "Ethernet105/1/2": "1000base-t"},
        ),
    )


def test_view_of_an_existing_device_adds_its_interfaces() -> None:
    added = InterfaceRecord(1, "Ethernet1/49/1", "other", True, None, "", None)
    reader = netbox(devices=[record()], interfaces={100: [added]})
    view = resolved(reader=reader).interface_view
    assert view is not None
    assert dict(view.current) == {"Ethernet1/49/1": "other"}


def test_fex_without_a_type() -> None:
    view = resolved(reader=netbox(device_types=[NEXUS])).interface_view
    assert view is not None
    assert view.fexes == (FEXType(105, "N2K-C2248TP-1GE"),)


# -- planning ----------------------------------------------------------------


def test_template_interfaces_keep_their_type() -> None:
    p = planned()
    assert p["Ethernet1/1"] == interfaces.Planned(
        "Ethernet1/1", None, True, 9216, "uplink", None, "template", lag="port-channel10"
    )
    assert p["Ethernet1/2"].enabled is False
    assert p["Ethernet1/2"].description == ""  # the device has none: cleared (D27)


def test_logical_interfaces_are_typed() -> None:
    p = planned()
    assert p["port-channel10"].type == "lag"
    for name in ("Vlan10", "loopback0", "nve1"):
        assert p[name].type == "virtual", name


def test_sub_interfaces_are_virtual_with_a_parent() -> None:
    p = planned()
    assert (p["Ethernet1/1.100"].type, p["Ethernet1/1.100"].parent) == ("virtual", "Ethernet1/1")
    assert p["port-channel10.20"].parent == "port-channel10"


def test_fex_ports_take_the_fex_types_type() -> None:
    p = planned()
    assert (p["Ethernet105/1/1"].type, p["Ethernet105/1/1"].origin) == ("1000base-t", "fex")
    assert (p["Ethernet105/1/48"].type, p["Ethernet105/1/48"].origin) == ("other", "unknown")


def test_unknown_physical_ports_are_other() -> None:
    assert planned()["Ethernet1/49/1"].type == "other"


def test_null_is_skipped() -> None:
    assert "Null0" not in planned()


def test_without_netbox_nothing_is_typed() -> None:
    inp = IngestInput(device_file(), snapshot())
    assert all(p.type is None for p in interfaces.plan(inp))


def test_failed_getter_plans_nothing() -> None:
    failed = GetterResult(status=GetterStatus.ERROR, error_type="X", error="boom")
    inp = resolved(make_snapshot(interfaces=failed))
    assert interfaces.plan(inp) == []
    assert interfaces.build(inp) == []
    report = run_check(inp)
    assert report.warnings == [
        "interfaces weren't collected (error); the interfaces slice is skipped"
    ]


# -- building ------------------------------------------------------------------


def test_entities() -> None:
    entities = {e.interface.name: e.interface for e in interfaces.build(resolved())}
    eth = entities["Ethernet1/1"]
    assert eth.device.name == "sw1.example.net"
    assert eth.device.site.name == "NYC-DC01"
    assert eth.type == ""  # unset: NetBox's template type stays
    assert (eth.enabled, eth.mtu, eth.description) == (True, 9216, "uplink")
    assert [t.name for t in eth.tags] == ["netboxsync"]
    assert not eth.HasField("parent")
    assert entities["Ethernet1/2"].HasField("description")  # sent empty, to clear it
    assert not entities["Ethernet1/2"].HasField("mtu")


def test_sub_interface_carries_its_parents_type() -> None:
    entities = {e.interface.name: e.interface for e in interfaces.build(resolved())}
    assert entities["port-channel10.20"].parent.name == "port-channel10"
    assert entities["port-channel10.20"].parent.type == "lag"
    assert entities["Ethernet1/1.100"].parent.type == ""  # from the template


# -- checking ----------------------------------------------------------------


def test_check_reports_what_is_created_and_what_is_odd() -> None:
    report = run_check(resolved())
    assert report.ok
    assert report.creates == ["10 interfaces (2 1000base-t, 1 lag, 2 other, 5 virtual)"]
    assert report.updates == [
        "3 interfaces from the device type (enabled, MTU, description)",
        "2 LAG member(s): port-channel10: Ethernet1/1, Ethernet1/2",
    ]
    assert report.warnings == [
        "2 interface(s) aren't in 'Nexus 93180YC-EX''s templates and will be created as "
        "'other': Ethernet1/49/1, Ethernet105/1/48"
    ]


def test_check_reports_template_names_the_device_lacks() -> None:
    snap = snapshot([iface("mgmt0"), iface("Ethernet1/1")])
    report = run_check(resolved(snap))
    assert (
        "1 interface(s) in NetBox (or 'Nexus 93180YC-EX''s templates) aren't on the device: "
        "Ethernet1/2" in report.warnings[0]
    )


def test_check_reports_a_fex_without_a_type() -> None:
    inp = resolved(reader=netbox(device_types=[NEXUS]))
    report = run_check(inp)
    assert report.warnings[0].startswith(
        "FEX 105 (N2K-C2248TP-1GE) has no device type in NetBox (by part number), so its "
        "3 ports are created as 'other'"
    )
    # Its ports aren't listed again among the unknown ones.
    assert report.warnings[1].endswith("'other': Ethernet1/49/1")


def test_many_names_are_cut_short() -> None:
    snap = snapshot([iface(f"Ethernet1/{n}/1") for n in range(10, 25)])
    report = run_check(resolved(snap))
    assert report.warnings[0].endswith("Ethernet1/19/1 and 5 more")


# -- verifying ---------------------------------------------------------------


def applied(inp: IngestInput, **changes: Any) -> FakeNetBox:
    """A NetBox where slice 2 was applied, with `changes` to one interface."""
    records = [
        InterfaceRecord(
            n,
            p.name,
            p.type or TEMPLATES.get(p.name),
            p.enabled,
            p.mtu,
            p.description,
            p.parent,
            p.lag,
            port_mode=p.port_mode,
        )
        for n, p in enumerate(interfaces.plan(inp))
    ]
    if changes:
        records[1] = replace(records[1], **changes)
    return netbox(devices=[record()], interfaces={100: records})


def test_verify_matches() -> None:
    inp = resolved()
    assert interfaces.verify(inp, applied(inp), timeout=0) == []


def test_verify_lists_differences() -> None:
    inp = resolved()
    problems = interfaces.verify(inp, applied(inp, description="old"), timeout=0)
    assert problems == ["interface 'Ethernet1/1' description is 'old', expected 'uplink'"]


def test_verify_missing_interface() -> None:
    inp = resolved()
    problems = interfaces.verify(inp, netbox(devices=[record()]), timeout=0)
    assert "interface 'mgmt0' is missing" in problems


def test_a_fex_port_created_as_other_gets_its_type_once_the_fex_type_is_there() -> None:
    # First ingest: the FEX type wasn't imported yet, so its ports became `other`.
    earlier = [
        InterfaceRecord(1, "Ethernet105/1/1", "other", True, None, "", None),
        InterfaceRecord(2, "Ethernet105/1/2", "other", True, None, "", None),
    ]
    inp = resolved(reader=netbox(devices=[record()], interfaces={100: earlier}))
    p = {x.name: x for x in interfaces.plan(inp)}
    assert p["Ethernet105/1/1"].type == "1000base-t"
    report = CheckReport()
    interfaces.check(inp, netbox(), report)
    assert report.updates[0] == (
        "2 interface type(s): Ethernet105/1/1 other -> 1000base-t, "
        "Ethernet105/1/2 other -> 1000base-t"
    )
    assert report.creates == ["8 interfaces (1 lag, 2 other, 5 virtual)"]


def test_a_template_interface_keeps_a_type_changed_in_netbox() -> None:
    edited = [InterfaceRecord(1, "Ethernet1/1", "10gbase-x-sfpp", True, None, "", None)]
    inp = resolved(reader=netbox(devices=[record()], interfaces={100: edited}))
    assert {x.name: x for x in interfaces.plan(inp)}["Ethernet1/1"].type is None


# -- LAGs (slice 3) ------------------------------------------------------------


def test_members_get_their_port_channel_bundled_or_not() -> None:
    p = planned()
    assert p["Ethernet1/1"].lag == "port-channel10"
    assert p["Ethernet1/2"].lag == "port-channel10"  # suspended, but configured
    assert p["Ethernet1/49/1"].lag is None


def test_member_entity_refers_to_the_port_channel() -> None:
    entities = {e.interface.name: e.interface for e in interfaces.build(resolved())}
    lag = entities["Ethernet1/1"].lag
    assert (lag.name, lag.type, lag.device.name) == ("port-channel10", "lag", "sw1.example.net")
    assert not entities["Vlan10"].HasField("lag")


def test_a_member_that_left_is_cleared() -> None:
    was = [InterfaceRecord(1, "Ethernet1/49/1", "other", True, None, "", None, "port-channel10")]
    inp = resolved(reader=netbox(devices=[record()], interfaces={100: was}))
    p = {x.name: x for x in interfaces.plan(inp)}
    assert p["Ethernet1/49/1"].clear_lag
    entities = {e.interface.name: e.interface for e in interfaces.build(inp)}
    cleared = entities["Ethernet1/49/1"]
    assert cleared.HasField("lag")
    assert cleared.lag.name == ""  # an empty reference: Diode clears the field
    report = run_check(inp)
    assert "1 interface(s) leave their LAG: Ethernet1/49/1" in report.updates


def test_membership_is_left_alone_when_port_channels_failed() -> None:
    was = [InterfaceRecord(1, "Ethernet1/49/1", "other", True, None, "", None, "port-channel10")]
    failed = GetterResult(status=GetterStatus.ERROR, error_type="X", error="boom")
    inp = resolved(
        snapshot(port_channels=failed), netbox(devices=[record()], interfaces={100: was})
    )
    assert all(p.lag is None and not p.clear_lag for p in interfaces.plan(inp))
    assert "port-channels weren't collected (error); LAG membership isn't changed" in (
        run_check(inp).warnings
    )


def test_members_the_device_did_not_report() -> None:
    inp = resolved(snapshot(channels=[port_channel("port-channel20", "Ethernet1/9")]))
    warnings = run_check(inp).warnings
    assert (
        "port-channel(s) not among the device's interfaces, created from the member "
        "reference: port-channel20" in warnings
    )
    assert "LAG member(s) not among the device's interfaces, skipped: Ethernet1/9" in warnings


def test_verify_reads_lag_back() -> None:
    inp = resolved()
    problems = interfaces.verify(inp, applied(inp, lag=None), timeout=0)
    assert problems == ["interface 'Ethernet1/1' lag is None, expected 'port-channel10'"]


# -- port_mode (D40) -----------------------------------------------------------


def nx_port(name: str, oper: str | None) -> NXOSSwitchport:
    mode = oper if oper in ("access", "trunk") else None
    return NXOSSwitchport(interface=name, mode=mode, oper_mode=oper)


def with_switchports(ports: list[Any], driver: str = "cisco-nxos") -> Snapshot:
    data = dump_result(driver, "switchports", ports)
    return snapshot(switchports=GetterResult(status=GetterStatus.OK, data=data))


NX_PORTS = [
    nx_port("Ethernet1/1", "trunk"),
    nx_port("Ethernet1/2", "down"),  # down: no mode right now
    nx_port("Ethernet105/1/1", "access"),
    nx_port("Ethernet105/1/2", "fex-fabric"),
    nx_port("port-channel10", "trunk"),
]


def modes(snap: Snapshot) -> dict[str, str | None]:
    return {p.name: p.port_mode for p in interfaces.plan(resolved(snap))}


def test_port_mode_is_the_reported_mode_and_routed_otherwise() -> None:
    got = modes(with_switchports(NX_PORTS))
    assert got["Ethernet1/1"] == "trunk"
    assert got["Ethernet105/1/1"] == "access"
    assert got["Ethernet105/1/2"] == "fex-fabric"
    assert got["port-channel10"] == "trunk"
    # Not a switchport: routed, whatever kind of interface it is.
    for name in ("mgmt0", "Ethernet1/49/1", "Ethernet1/1.100", "loopback0", "Vlan10", "nve1"):
        assert got[name] == "routed", name
    # Down: NetBox's value is kept.
    assert got["Ethernet1/2"] is None


def test_ios_static_access_is_access() -> None:
    def ios(name: str, oper: str | None, admin: str) -> IOSSwitchport:
        mode = {"static access": "access", "trunk": "trunk"}.get(oper or "")
        return IOSSwitchport(interface=name, mode=mode, oper_mode=oper, admin_mode=admin)

    class Snap:
        def status(self, getter: str) -> GetterStatus:
            return GetterStatus.OK

        def get(self, getter: str) -> list[IOSSwitchport]:
            return [
                ios("GigabitEthernet1/0/1", "static access", "static access"),
                ios("GigabitEthernet1/0/2", None, "dynamic auto"),  # down: no mode printed
            ]

    got = interfaces.port_modes(cast(IngestInput, SimpleNamespace(snapshot=Snap())))
    assert got == {"GigabitEthernet1/0/1": "access", "GigabitEthernet1/0/2": ""}
    assert interfaces._port_mode("GigabitEthernet1/0/2", got) is None


def test_without_switchports_port_mode_is_left_alone() -> None:
    assert set(modes(snapshot()).values()) == {None}


def test_port_mode_is_sent_as_a_custom_field() -> None:
    inp = resolved(with_switchports(NX_PORTS))
    entities = {e.interface.name: e.interface for e in interfaces.build(inp)}
    assert entities["Ethernet1/1"].custom_fields["port_mode"].text == "trunk"
    assert entities["loopback0"].custom_fields["port_mode"].text == "routed"
    assert "port_mode" not in entities["Ethernet1/2"].custom_fields


def test_port_mode_is_read_back() -> None:
    inp = resolved(with_switchports(NX_PORTS))
    assert interfaces.verify(inp, applied(inp), timeout=0) == []
    problems = interfaces.verify(inp, applied(inp, port_mode="access"), timeout=0)
    assert problems == ["interface 'Ethernet1/1' port_mode is 'access', expected 'trunk'"]


def test_the_port_mode_field_must_exist() -> None:
    report = CheckReport()
    interfaces.check(resolved(), netbox(custom_fields=[]), report)
    assert report.errors == [
        "custom field 'port_mode' doesn't exist: create it in NetBox (Customization > Custom "
        "Fields: object type DCIM > Interface, type Text) (D40)"
    ]
