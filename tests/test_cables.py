"""Cables from CDP/LLDP neighbours (D41, slice a)."""

from typing import Any

from netsdk.cisco.nxos import NXOSNeighbor

from netboxsync import cables, ingest
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, DeviceRecord, InterfaceRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_interfaces import netbox, snapshot
from tests.test_netbox_check import FakeNetBox

ME = "sw1.example.net"


def nb(local: str, name: str, port: str | None, protocol: str = "cdp") -> NXOSNeighbor:
    return NXOSNeighbor(
        protocol=protocol, local_interface=local, remote_name=name, remote_port=port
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
    assert entity.cable.status == "active"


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
    assert report.warnings == [
        "1 neighbour(s) aren't in NetBox, so no cable yet (placeholders come with D41 "
        "slice b): oob-sw (mgmt0)",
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
