"""Cables from CDP/LLDP neighbours (D41, slice a)."""

from dataclasses import replace
from typing import Any

from netsdk.cisco.nxos import NXOSNeighbor

from netboxsync import cables, ingest
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, DeviceRecord, DeviceTypeRecord, InterfaceRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_interfaces import netbox, snapshot
from tests.test_netbox_check import FakeNetBox

ME = "sw1.example.net"


def nb(local: str, name: str, port: str | None, protocol: str = "cdp", **kw: Any) -> NXOSNeighbor:
    return NXOSNeighbor(
        protocol=protocol, local_interface=local, remote_name=name, remote_port=port, **kw
    )


def snap(*found: NXOSNeighbor) -> Snapshot:
    data = dump_result("cisco-nxos", "neighbors", list(found))
    return snapshot(neighbors=GetterResult(status=GetterStatus.OK, data=data))


def port(device_id: int, name: str, **kw: Any) -> InterfaceRecord:
    return InterfaceRecord(device_id * 10, name, "25gbase-x-sfp28", True, None, "", None, **kw)


def far(device_id: int, name: str, site: str = "NYC-DC01") -> DeviceRecord:
    return record(id=device_id, name=name, chassis_serial=f"S{device_id}", site=site)


SW2 = far(200, "SW2.corp.example.net", site="SFO-DC01")
SW2_PORTS = [port(200, "Ethernet1/49"), port(200, "Ethernet1/50"), port(200, "mgmt0")]


def reader(
    ours: list[InterfaceRecord] | None = None,
    others: list[DeviceRecord] | None = None,
    ports: dict[int, list[InterfaceRecord]] | None = None,
) -> FakeNetBox:
    return netbox(
        devices=[record(), *(others if others is not None else [SW2])],
        interfaces={100: ours or [], **(ports if ports is not None else {200: SW2_PORTS})},
    )


def resolved(s: Snapshot, r: FakeNetBox) -> IngestInput:
    return ingest.resolve(device_file(), s, r)


def run_check(inp: IngestInput, r: FakeNetBox) -> CheckReport:
    report = CheckReport()
    cables.check(inp, r, report)
    return report


# -- names -----------------------------------------------------------------------


def test_brackets_are_dropped_from_names() -> None:
    assert cables.clean_name("SW2(FDO1234ABCD)") == "SW2"
    assert cables.clean_name("(FDO1234ABCD)") == ""
    assert cables.clean_name(None) == ""
    # NX-OS prints "null" for a neighbour without a system name.
    assert cables.clean_name("null") == ""
    assert cables.clean_name("NULL") == ""


def names(name: str, *netbox_names: str) -> list[str]:
    found = [far(n, x) for n, x in enumerate(netbox_names, start=500)]
    return [d.name for d in cables.match(name, found)]


def test_a_dot_in_a_hostname_isnt_a_domain() -> None:
    # The bug: "SW-1.1-NEW.company.com" was cut to "SW-1".
    assert names("sw-1.1-new.company.com", "SW-1", "SW-1.1-NEW") == ["SW-1.1-NEW"]
    assert names("sw-1.company.com", "SW-1", "SW-1.1-NEW") == ["SW-1"]
    assert names("sw-1.1-new", "SW-1", "SW-1.1-NEW.company.com") == ["SW-1.1-NEW.company.com"]


def test_listed_domains_settle_what_dots_cant() -> None:
    netbox_names = ("SW-1.company.com", "SW-1.1-NEW.company.com")
    found = [far(n, x) for n, x in enumerate(netbox_names, start=500)]
    # Without domains "sw-1" could be either; with them it's SW-1.
    assert len(cables.match("sw-1", found)) == 2
    assert [d.name for d in cables.match("sw-1", found, ("company.com",))] == ["SW-1.company.com"]
    # A neighbour's FQDN in another listed domain than NetBox's.
    other = [far(600, "SW-1.1-NEW.corp.company.com")]
    domains = ("company.com", "corp.company.com")
    assert cables.match("sw-1.1-new.company.com", other, domains) == other


def test_resolve_looks_up_the_name_without_its_domain() -> None:
    r = reader(others=[far(200, "SW-1.1-NEW.corp.company.com")], ports={200: SW2_PORTS})
    inp = ingest.resolve(
        device_file(),
        snap(nb("Ethernet1/1", "SW-1.1-NEW.company.com", "Eth1/49")),
        r,
        domains=("company.com", "corp.company.com"),
    )
    assert [str(link) for link in cables.plan(inp).links] == [
        "Ethernet1/1 <-> SW-1.1-NEW.corp.company.com Ethernet1/49"
    ]


def test_the_same_name_wins() -> None:
    assert names("sw-1.1-new", "SW-1.1-NEW", "SW-1.1-NEW.company.com") == ["SW-1.1-NEW"]


def test_a_name_netbox_has_with_two_domains_is_ambiguous() -> None:
    assert len(names("sw2", "sw2.a.example.net", "sw2.b.example.net")) == 2
    assert names("sw2", "sw20.example.net") == []


def test_abbreviated_ports_are_expanded() -> None:
    assert cables.expand("Gi1/0/1") == "GigabitEthernet1/0/1"
    assert cables.expand("Eth1/49") == "Ethernet1/49"
    assert cables.expand("Te1/1/4") == "TenGigabitEthernet1/1/4"
    assert cables.expand("mgmt0") == "mgmt0"  # not IOS's Management0
    assert cables.expand("eth0") == "Ethernet0"  # tried only after the name as reported


# -- planning --------------------------------------------------------------------


def test_a_neighbour_in_netbox_gets_a_cable() -> None:
    inp = resolved(snap(nb("Ethernet1/1", "SW2(FDO1)", "Eth1/49")), reader())
    p = cables.plan(inp)
    assert [str(link) for link in p.links] == ["Ethernet1/1 <-> SW2.corp.example.net Ethernet1/49"]
    assert p.removals == []
    [entity] = cables.build(inp)
    a, b = entity.cable.a_terminations[0], entity.cable.b_terminations[0]
    assert (a.object_interface.name, a.object_interface.device.name) == ("Ethernet1/1", ME)
    assert (b.object_interface.name, b.object_interface.device.name) == ("Ethernet1/49", SW2.name)
    assert b.object_interface.device.site.name == "SFO-DC01"
    assert entity.cable.status == "connected"  # not "active": NetBox refuses it


def test_the_port_as_reported_wins_over_the_expanded_one() -> None:
    ports = {200: [port(200, "mgmt0"), port(200, "Management0")]}
    inp = resolved(snap(nb("mgmt0", "sw2", "mgmt0")), reader(ports=ports))
    assert cables.plan(inp).links[0].port == "mgmt0"


def test_a_cable_netbox_has_is_left_alone() -> None:
    ours = [port(100, "Ethernet1/1", cable_id=7, link_peer=(SW2.name, "Ethernet1/49"))]
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Ethernet1/49")), reader(ours))
    p = cables.plan(inp)
    assert (p.links, p.removals, len(p.agreeing)) == ([], [], 1)


def test_a_path_through_patch_panels_counts() -> None:
    ours = [port(100, "Ethernet1/1", cable_id=7, connected=(SW2.name, "Ethernet1/49"))]
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Ethernet1/49")), reader(ours))
    assert cables.plan(inp).links == []


def test_cdp_wins_over_cables_on_both_ends() -> None:
    ours = [port(100, "Ethernet1/1", cable_id=7, link_peer=("sw9", "Ethernet1/4"))]
    theirs = {200: [port(200, "Ethernet1/49", cable_id=8, link_peer=("sw3", "Gi0/1"))]}
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Eth1/49")), reader(ours, ports=theirs))
    p = cables.plan(inp)
    assert [r.cable_id for r in p.removals] == [7, 8]
    assert p.removals[0].why == (
        "cable #7 Ethernet1/1 <-> sw9 Ethernet1/4: "
        "CDP says Ethernet1/1 <-> SW2.corp.example.net Ethernet1/49"
    )
    assert len(p.links) == 1


def test_one_cable_on_both_ends_is_deleted_once() -> None:
    # Our Ethernet1/2 was cabled to SW2's Ethernet1/49; CDP now sees it on Ethernet1/1.
    ours = [port(100, "Ethernet1/2", cable_id=7, link_peer=(SW2.name, "Ethernet1/49"))]
    theirs = {200: [port(200, "Ethernet1/49", cable_id=7, link_peer=(ME, "Ethernet1/2"))]}
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Eth1/49")), reader(ours, ports=theirs))
    assert [r.cable_id for r in cables.plan(inp).removals] == [7]


def test_cdp_wins_over_lldp_and_disagreement_gives_no_cable() -> None:
    inp = resolved(
        snap(
            nb("Ethernet1/1", "sw2", "Eth1/49"),
            nb("Ethernet1/1", "sw2.corp.example.net", "Ethernet1/50", protocol="lldp"),
            nb("Ethernet1/2", "sw2", "Eth1/50"),
            nb("Ethernet1/2", "sw3", "Gi0/1"),
        ),
        reader(),
    )
    p = cables.plan(inp)
    assert [link.port for link in p.links] == ["Ethernet1/49"]
    assert p.disagree == ["Ethernet1/2: sw2 Eth1/50, sw3 Gi0/1"]


def test_two_ports_claiming_one_far_port_give_no_cable() -> None:
    inp = resolved(
        snap(nb("Ethernet1/1", "sw2", "Eth1/49"), nb("Ethernet1/2", "sw2", "Eth1/49")),
        reader(),
    )
    p = cables.plan(inp)
    assert p.links == []
    assert len(p.disagree) == 2


def test_what_gets_no_cable_is_reported() -> None:
    other_sw2 = far(201, "sw2.lab.example.net")
    r = reader(others=[far(200, "sw2.corp.example.net"), other_sw2, far(300, "sw3")])
    inp = resolved(
        snap(
            nb("Ethernet1/1", "sw2", "Eth1/49"),  # two devices
            nb("Ethernet1/2", "sw3", "Gi0/9"),  # no such port
            nb("mgmt0", "oob-sw", "Gi0/1"),  # not in NetBox
            nb("Vlan10", "phone", None),  # no port
        ),
        r,
    )
    report = run_check(inp, r)
    assert report.errors == [
        "Ethernet1/1: neighbour 'sw2' matches devices 'sw2.corp.example.net', "
        "'sw2.lab.example.net': can't tell which, so no cable (D41)"
    ]
    assert report.warnings[1:] == [
        "1 neighbour port(s) aren't in NetBox, so no cable: Ethernet1/2: sw3 has no 'Gi0/9'",
        "1 neighbour(s) didn't say their name or port, so no cable: Vlan10 (phone)",
    ]


def test_check_lists_creates_and_deletions() -> None:
    ours = [port(100, "Ethernet1/1", cable_id=7, link_peer=("sw9", "Ethernet1/4"))]
    r = reader(ours)
    report = run_check(resolved(snap(nb("Ethernet1/1", "sw2", "Eth1/49")), r), r)
    assert report.creates == ["1 cable(s): Ethernet1/1 <-> SW2.corp.example.net Ethernet1/49"]
    assert report.warnings[0].startswith(
        "1 cable(s) deleted with the write token, CDP/LLDP wins (D41): cable #7"
    )


def test_without_neighbours_the_slices_are_skipped() -> None:
    r = reader()
    inp = resolved(snapshot(), r)
    assert cables.build(inp) == []
    assert run_check(inp, r).warnings == [
        "neighbours weren't collected (missing); the cable slices are skipped"
    ]


def test_a_neighbour_without_a_name_isnt_looked_up() -> None:
    # Its name was only an NX-OS serial; looking up "" failed in NetBox (500).
    class Strict(FakeNetBox):
        def devices(self, **kw: Any) -> list[DeviceRecord]:
            assert all(v != "" for v in kw.values()), kw
            return super().devices(**kw)

    base = reader()
    r = Strict(base.objects, devices=base.device_list, interfaces=base.interface_list)
    inp = resolved(snap(nb("Ethernet1/1", "(FDO1234)", "Eth1/49")), r)
    assert cables.plan(inp).portless == ["Ethernet1/1 (no name: '(FDO1234)')"]


def test_reader_drops_empty_filters() -> None:
    from types import SimpleNamespace

    from netboxsync.netbox import PynetboxReader

    calls: list[dict[str, Any]] = []

    def filter_(**kw: Any) -> list[Any]:
        calls.append(kw)
        return []

    api = SimpleNamespace(dcim=SimpleNamespace(devices=SimpleNamespace(filter=filter_)))
    PynetboxReader(api).devices(name="", name_prefix="sw2.")
    assert calls == [{"name__isw": "sw2."}]


def test_only_ports_the_interfaces_slice_sends_count() -> None:
    inp = resolved(snap(nb("Ethernet9/9", "sw2", "Eth1/49")), reader())
    assert cables.plan(inp).links == []


# -- writing and reading back ---------------------------------------------------


class Writer:
    def __init__(self) -> None:
        self.deleted: list[int] = []

    def delete_cable(self, cable_id: int) -> None:
        self.deleted.append(cable_id)


def test_stale_cables_are_deleted_or_listed_on_a_dry_run() -> None:
    ours = [port(100, "Ethernet1/1", cable_id=7, link_peer=("sw9", "Ethernet1/4"))]
    r = reader(ours)
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Eth1/49")), r)
    assert cables.remove_stale(inp, r, None)[0].startswith("would delete cable #7")
    writer = Writer()
    done = cables.remove_stale(inp, r, lambda: writer)
    assert writer.deleted == [7]
    assert done[0].startswith("deleted cable #7")


def test_verify_reads_our_ports_back() -> None:
    r = reader()
    inp = resolved(snap(nb("Ethernet1/1", "sw2", "Eth1/49")), r)
    problems = cables.verify(inp, r, timeout=0)
    assert problems == ["Ethernet1/1 has no cable to SW2.corp.example.net Ethernet1/49"]
    r.interface_list[100] = [
        port(100, "Ethernet1/1", cable_id=9, link_peer=(SW2.name, "Ethernet1/49"))
    ]
    assert cables.verify(inp, r, timeout=0) == []


# -- placeholders (D41 b1) -------------------------------------------------------

PHONE = nb(
    "Ethernet1/1",
    "SEP001122334455.company.com",
    "Port 1",
    remote_platform="Cisco IP Phone 8845",
    capabilities=("host", "phone"),
)
ACCESS = nb(
    "Ethernet1/2",
    "ACC-SW-9.company.com",
    "Gi1/0/48",
    remote_platform="cisco WS-C3850-24T",
    capabilities=("switch", "igmp"),
)
C3850 = DeviceTypeRecord(80, "Catalyst 3850-24T", "Cisco", 1.0, True, part_number="WS-C3850-24T")


def with_types(**kw: Any) -> FakeNetBox:
    r = reader(**kw)
    r.type_list.append(C3850)
    r.templates[80] = {"GigabitEthernet1/0/48": "1000base-t", "GigabitEthernet1/0/1": "1000base-t"}
    return r


def placeholders_of(inp: IngestInput) -> dict[str, cables.Placeholder]:
    return {ph.name: ph for ph in cables.plan(inp).placeholders}


def test_an_unknown_neighbour_becomes_a_placeholder() -> None:
    r = with_types()
    inp = ingest.resolve(device_file(), snap(PHONE, ACCESS), r, domains=("company.com",))
    got = placeholders_of(inp)
    phone, access = got["SEP001122334455"], got["ACC-SW-9"]
    assert (phone.role, phone.model, phone.manufacturer, phone.typed) == (
        "phone",
        "Placeholder",
        "Cisco",
        False,
    )
    assert (access.role, access.model, access.typed) == ("switch", "Catalyst 3850-24T", True)
    assert access.site == "NYC-DC01"
    assert access.description == "placeholder: seen by sw1.example.net Ethernet1/2 via CDP"
    assert access.chassis_serial == "placeholder:ACC-SW-9"
    p = cables.plan(inp)
    # The 3850's port comes from its type; the phone's generic type has none.
    assert [(pp.device, pp.name) for pp in p.placeholder_ports] == [("SEP001122334455", "Port 1")]
    assert sorted(str(link) for link in p.links) == [
        "Ethernet1/1 <-> SEP001122334455 Port 1",
        "Ethernet1/2 <-> ACC-SW-9 GigabitEthernet1/0/48",
    ]


def test_placeholder_entities() -> None:
    r = with_types()
    inp = ingest.resolve(device_file(), snap(ACCESS), r, domains=("company.com",))
    [entity] = cables.build_placeholders(inp)
    d = entity.device
    assert (d.name, d.site.name, d.status, d.role.name) == (
        "ACC-SW-9",
        "NYC-DC01",
        "planned",
        "switch",
    )
    assert (d.device_type.model, d.device_type.manufacturer.name) == ("Catalyst 3850-24T", "Cisco")
    assert d.custom_fields["chassis_serial"].text == "placeholder:ACC-SW-9"
    assert cables.build_placeholder_ports(inp) == []


def test_an_nxos_serial_is_the_placeholders_and_finds_a_device() -> None:
    r = reader(others=[])
    inp = resolved(snap(nb("Ethernet1/1", "N9K-9(FDO777)", "Eth1/1")), r)
    assert placeholders_of(inp)["N9K-9"].chassis_serial == "FDO777"
    # NetBox has it under another name: the serial finds it.
    renamed = far(200, "core-9")
    r = reader(others=[replace(renamed, chassis_serial="FDO777")], ports={200: SW2_PORTS})
    inp = resolved(snap(nb("Ethernet1/1", "N9K-9(FDO777)", "Eth1/49")), r)
    assert [link.device for link in cables.plan(inp).links] == ["core-9"]


def test_lldp_mac_ports_take_the_port_description() -> None:
    server = nb(
        "Ethernet1/1",
        "esx01",
        "0011.2233.4455",
        protocol="lldp",
        remote_port_description="vmnic0",
        capabilities=("station",),
    )
    inp = resolved(snap(server), reader())
    ph = placeholders_of(inp)["esx01"]
    assert (ph.role, ph.manufacturer) == ("server", "Unknown")
    assert [pp.name for pp in cables.plan(inp).placeholder_ports] == ["vmnic0"]


def test_one_placeholder_for_a_neighbour_on_two_ports() -> None:
    inp = resolved(
        snap(nb("Ethernet1/1", "acc-9", "Gi1/0/47"), nb("Ethernet1/2", "acc-9", "Gi1/0/48")),
        reader(),
    )
    p = cables.plan(inp)
    assert [ph.name for ph in p.placeholders] == ["acc-9"]
    assert len(p.links) == 2


def test_an_existing_placeholder_gets_new_ports() -> None:
    ph = replace(
        far(300, "acc-9"), status="planned", description="placeholder: seen by x y via CDP"
    )
    r = reader(others=[ph], ports={300: [port(300, "GigabitEthernet1/0/47")]})
    inp = resolved(snap(nb("Ethernet1/1", "acc-9", "Gi1/0/48")), r)
    p = cables.plan(inp)
    assert p.placeholders == []
    assert [(pp.device, pp.name) for pp in p.placeholder_ports] == [
        ("acc-9", "GigabitEthernet1/0/48")
    ]
    assert p.unknown_ports == []


def test_devices_of_this_run_get_no_placeholder() -> None:
    inp = ingest.resolve(
        device_file(),
        snap(nb("Ethernet1/1", "acc-9.company.com", "Gi1/0/48")),
        reader(),
        in_run=("ACC-9",),
    )
    p = cables.plan(inp)
    assert (p.placeholders, p.links) == ([], [])
    assert p.in_run == ["acc-9.company.com (Ethernet1/1)"]


# -- adopting a placeholder (D41 b2) --------------------------------------------


def placeholder(device_id: int, name: str, type_id: int = 50, **kw: Any) -> DeviceRecord:
    values: dict[str, Any] = {
        "id": device_id,
        "name": name,
        "chassis_serial": f"placeholder:{name}",
        "site": "SFO-DC01",
        "status": "planned",
        "description": "placeholder: seen by sw9 Ethernet1/1 via CDP",
        "device_type_id": type_id,
        "device_type": "Nexus 93180YC-EX" if type_id == 50 else "Placeholder",
    }
    values.update(kw)
    return record(**values)


def adopt(*placeholders: DeviceRecord, **kw: Any) -> tuple[IngestInput, FakeNetBox]:
    r = netbox(devices=list(placeholders), **kw)
    inp = ingest.resolve(device_file(), snapshot(), r, domains=("example.net",))
    return inp, r


def adoption_report(inp: IngestInput, r: FakeNetBox) -> CheckReport:
    report = CheckReport()
    cables.check_adoption(inp, r, report)
    return report


def test_a_placeholder_of_the_devices_type_is_adopted() -> None:
    inp, r = adopt(placeholder(300, "sw1"))
    assert inp.adopting is not None
    assert inp.adopting.id == 300
    report = adoption_report(inp, r)
    assert report.ok
    assert report.updates == [
        "adopting placeholder #300 'sw1' in site 'SFO-DC01': renamed to 'sw1.example.net', "
        "moved to site 'NYC-DC01'; its cables are kept (D41)"
    ]
    [entity] = cables.build_adoption(inp)
    d = entity.device
    assert (d.name, d.site.name) == ("sw1", "SFO-DC01")  # found by its own name and site
    assert d.custom_fields["chassis_serial"].text == "FDO12345678"
    assert d.HasField("description")
    assert d.description == ""


def test_the_device_check_takes_the_placeholder_as_the_device() -> None:
    from netboxsync import devices

    inp, r = adopt(placeholder(300, "sw1"))
    report = CheckReport()
    devices.check(inp, r, report)
    assert report.ok, report.errors
    assert not any("will be created" in c or "device 'sw1" in c for c in report.creates)


def test_its_ports_are_the_devices_own() -> None:
    ports = {300: [InterfaceRecord(3000, "Ethernet1/49", "other", True, None, "", None)]}
    inp, _ = adopt(placeholder(300, "sw1"), interfaces=ports)
    assert inp.interface_view is not None
    assert "Ethernet1/49" in inp.interface_view.current


def test_an_advertised_serial_finds_the_placeholder_whatever_its_name() -> None:
    inp, _ = adopt(placeholder(300, "N9K-OLD", chassis_serial="FDO12345678"))
    assert inp.adopting is not None
    assert inp.adopting.id == 300


class DeviceWriter:
    def __init__(self) -> None:
        self.deleted: list[int] = []
        self.cables: list[int] = []

    def delete_cable(self, cable_id: int) -> None:
        self.cables.append(cable_id)

    def delete_device(self, device_id: int) -> None:
        self.deleted.append(device_id)


def test_a_generic_placeholder_is_deleted_and_replaced() -> None:
    inp, r = adopt(placeholder(300, "sw1", type_id=90))
    assert inp.adopting is None
    assert [p.id for p in inp.discarded] == [300]
    assert cables.build_adoption(inp) == []
    report = adoption_report(inp, r)
    assert report.ok
    assert (
        "placeholder #300 'sw1' in site 'SFO-DC01' is deleted with the write token"
        in (report.warnings[0])
    )
    assert "its type is 'Placeholder', this device's 'Nexus 93180YC-EX'" in report.warnings[0]
    assert cables.delete_placeholders(inp, r, None) == [
        "would delete placeholder #300 'sw1' in site 'SFO-DC01'"
    ]
    # Its cables go first: left behind, they held the far ports (found live).
    r.interface_list[300] = [port(300, "Ethernet1/49", cable_id=7), port(300, "mgmt0")]
    writer = DeviceWriter()
    done = cables.delete_placeholders(inp, r, lambda: writer)
    assert (writer.cables, writer.deleted) == ([7], [300])
    assert done == ["deleted placeholder #300 'sw1' in site 'SFO-DC01' and its 1 cable(s)"]


def test_the_device_check_doesnt_take_a_doomed_placeholder_for_the_device() -> None:
    from netboxsync import devices

    doomed = placeholder(300, "sw1.example.net", type_id=90, site="NYC-DC01", site_id=10)
    inp, r = adopt(doomed)
    report = CheckReport()
    devices.check(inp, r, report)
    assert not any("chassis replaced" in u for u in report.updates)
    assert any("will be created" in c or "device 'sw1.example.net'" in c for c in report.creates)


def test_of_two_placeholders_the_oldest_of_the_type_is_adopted() -> None:
    inp, r = adopt(placeholder(301, "SW1.example.net"), placeholder(300, "sw1"))
    assert inp.adopting is not None
    assert inp.adopting.id == 300
    assert [p.id for p in inp.discarded] == [301]
    report = adoption_report(inp, r)
    assert "another placeholder of this device is adopted" in report.warnings[0]


def test_a_placeholder_next_to_the_device_itself_is_deleted() -> None:
    inp, r = adopt(placeholder(300, "sw1", device_type_id=50), record(id=100))
    assert inp.adopting is None
    assert [p.id for p in inp.discarded] == [300]
    assert "NetBox has the device itself" in adoption_report(inp, r).warnings[0]


def test_no_placeholder_nothing_to_do() -> None:
    inp, r = adopt()
    assert (inp.placeholders, cables.build_adoption(inp)) == ((), [])
    assert adoption_report(inp, r).updates == []


def test_verify_adoption() -> None:
    inp, r = adopt(placeholder(300, "sw1"))
    assert cables.verify_adoption(inp, r, timeout=0) == [
        "placeholder #300 'sw1' doesn't have chassis serial 'FDO12345678'"
    ]
    r.device_list[0] = replace(r.device_list[0], chassis_serial="FDO12345678", description="")
    assert cables.verify_adoption(inp, r, timeout=0) == []


def test_role_from_capabilities() -> None:
    assert cables.role_of(("router", "switch", "igmp")) == "switch"
    assert cables.role_of(("router", "trans-bridge")) == "access-point"
    assert cables.role_of(("router",)) == "router"
    assert cables.role_of(("repeater",)) == "unknown"


def test_lldp_codes_printed_together_are_split() -> None:
    # netsdk splits LLDP codes only at commas: "BR" comes as one "br".
    assert cables.capabilities(("br",)) == ("bridge", "router")
    assert cables.capabilities(("BR", "router")) == ("bridge", "router")
    assert cables.capabilities(("station", "other")) == ("other", "station")
    assert cables.role_of(cables.capabilities(("br",))) == "switch"


def test_capabilities_merge_cdp_and_lldp() -> None:
    inp = resolved(
        snap(
            nb("Ethernet1/1", "acc-9", "Gi1/0/48", capabilities=("router",)),
            nb("Ethernet1/1", "acc-9", "Gi1/0/48", protocol="lldp", capabilities=("br",)),
        ),
        reader(),
    )
    assert placeholders_of(inp)["acc-9"].role == "switch"


def test_part_numbers_from_cdp_platforms() -> None:
    assert cables.part_number("cisco WS-C3850-24T") == "WS-C3850-24T"
    assert cables.part_number("N9K-C93180YC-EX") == "N9K-C93180YC-EX"
    assert cables.part_number("Cisco IP Phone 8845") is None
    assert cables.part_number(None) is None


def test_verify_placeholders_and_their_ports() -> None:
    r = reader()
    inp = resolved(snap(nb("Ethernet1/1", "acc-9", "Gi1/0/48")), r)
    assert cables.verify_placeholders(inp, r, timeout=0) == ["placeholder 'acc-9' isn't in NetBox"]
    r.device_list.append(far(300, "acc-9"))
    assert cables.verify_placeholders(inp, r, timeout=0) == []
    assert cables.verify_placeholder_ports(inp, r, timeout=0) == [
        "placeholder 'acc-9' has no port 'GigabitEthernet1/0/48'"
    ]


# -- a stack as the neighbour (D44 slice 4) ----------------------------------------


def test_a_stacks_far_port_is_on_the_member_that_has_it() -> None:
    from netboxsync.netbox import VirtualChassisRecord

    head = replace(far(400, "STACK-1"), virtual_chassis="STACK-1", vc_position=1)
    two = replace(far(402, "STACK-1:2"), virtual_chassis="STACK-1", vc_position=2)
    r = reader(
        others=[head, two],
        ports={
            400: [port(400, "GigabitEthernet1/0/48"), port(400, "FastEthernet0")],
            402: [port(402, "GigabitEthernet2/0/48"), port(402, "FastEthernet0")],
        },
    )
    r.chassis = [VirtualChassisRecord(9, "STACK-1", 400, "STACK-1")]
    inp = resolved(
        snap(
            nb("Ethernet1/1", "STACK-1.company.com", "Gi2/0/48"),
            nb("Ethernet1/2", "STACK-1.company.com", "Gi1/0/48"),
            nb("mgmt0", "STACK-1.company.com", "Fa0"),
        ),
        r,
    )
    p = cables.plan(inp)
    assert sorted(str(link) for link in p.links) == [
        "Ethernet1/1 <-> STACK-1:2 GigabitEthernet2/0/48",
        "Ethernet1/2 <-> STACK-1 GigabitEthernet1/0/48",
        # Each member has a FastEthernet0: the stack's own name's is used.
        "mgmt0 <-> STACK-1 FastEthernet0",
    ]
    assert p.unknown_ports == []
    entity = next(
        e
        for e in cables.build(inp)
        if e.cable.a_terminations[0].object_interface.name == "Ethernet1/1"
    )
    assert entity.cable.b_terminations[0].object_interface.device.name == "STACK-1:2"


def test_a_cable_netbox_has_to_a_member_port_is_left_alone() -> None:
    from netboxsync.netbox import VirtualChassisRecord

    head = replace(far(400, "STACK-1"), virtual_chassis="STACK-1", vc_position=1)
    two = replace(far(402, "STACK-1:2"), virtual_chassis="STACK-1", vc_position=2)
    ours = [port(100, "Ethernet1/1", cable_id=7, link_peer=("STACK-1:2", "GigabitEthernet2/0/48"))]
    member_port = port(402, "GigabitEthernet2/0/48", cable_id=7, link_peer=(ME, "Ethernet1/1"))
    r = reader(ours, others=[head, two], ports={400: [], 402: [member_port]})
    r.chassis = [VirtualChassisRecord(9, "STACK-1", 400, "STACK-1")]
    inp = resolved(snap(nb("Ethernet1/1", "STACK-1", "Gi2/0/48")), r)
    p = cables.plan(inp)
    assert (p.links, p.removals, len(p.agreeing)) == ([], [], 1)
