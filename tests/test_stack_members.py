"""IOS switch stacks (D44, slice 2): member devices and the virtual chassis."""

from typing import Any

from netsdk.cisco.ios import IOSFacts, IOSInterface, IOSStackMember

from netboxsync import cli, ingest
from netboxsync import stacks as stacks_
from netboxsync.config import load_device_file
from netboxsync.inputs import IngestInput
from netboxsync.netbox import (
    CheckReport,
    DeviceTypeRecord,
    VirtualChassisRecord,
)
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, FakeNetBox
from tests.test_snapshot import make_snapshot

HOST = "SW3"
T48 = DeviceTypeRecord(
    70,
    "Catalyst 3750-48TS",
    "Cisco",
    1.0,
    True,
    part_number="WS-C3750-48TS-S",
    interface_template_count=2,
)
T24 = DeviceTypeRecord(
    71,
    "Catalyst 3750-24TS",
    "Cisco",
    1.0,
    True,
    part_number="WS-C3750-24TS-S",
    interface_template_count=2,
)


def member(number: int, model: str = "WS-C3750-48TS-S", master: bool = False) -> IOSStackMember:
    return IOSStackMember(
        number=number,
        model=model,
        serial_number=f"FOC{number}",
        master=master,
        priority=15 - number,
        ready=True,
    )


def stack_snapshot(*members: IOSStackMember) -> Snapshot:
    members = members or (member(1), member(2, "WS-C3750-24TS-S", master=True), member(3))
    facts = IOSFacts(
        hostname=HOST,
        vendor="Cisco",
        model="WS-C3750-24TS",
        serial_number="FOC2",
        os_version="15.2(4)E10",
    )
    ifaces = [
        IOSInterface(
            name="GigabitEthernet1/0/1",
            enabled=True,
            oper_up=True,
            link_status="up",
            protocol_status="up",
        )
    ]

    def ok(getter: str, data: Any) -> GetterResult:
        return GetterResult(status=GetterStatus.OK, data=dump_result("cisco-ios", getter, data))

    return Snapshot(
        device_label="sw3",
        driver="cisco-ios",
        sdk_version="0.1.2",
        netboxsync_version="0.1.0",
        collected_at=make_snapshot().collected_at,
        getters={
            "facts": ok("facts", facts),
            "interfaces": ok("interfaces", ifaces),
            "stack_members": ok("stack_members", list(members)),
        },
    )


def netbox(**kw: Any) -> FakeNetBox:
    values: dict[str, Any] = {
        "device_types": [T48, T24],
        "templates": {
            70: {"GigabitEthernet{vc_position:1}/0/1": "1000base-t"},
            71: {"GigabitEthernet1/0/1": "1000base-t"},  # not renamed yet
        },
    }
    values.update(kw)
    return FakeNetBox(NETBOX.objects, **values)


def stack_input(
    snap: Snapshot | None = None, reader: FakeNetBox | None = None, **df: Any
) -> tuple[IngestInput, FakeNetBox]:
    r = reader or netbox()
    values: dict[str, Any] = {"driver": "cisco-ios", "rack": "A-12"}
    values.update(df)
    return ingest.resolve(device_file(**values), snap or stack_snapshot(), r), r


def members_report(inp: IngestInput, r: FakeNetBox) -> CheckReport:
    report = CheckReport()
    stacks_.check_members(inp, r, report)
    return report


def test_a_stack_is_its_lowest_switch_plus_members() -> None:
    inp, _ = stack_input()
    assert [m.number for m in inp.stack] == [1, 2, 3]
    assert inp.serial == "FOC1"  # switch 1's, not the master's
    assert inp.model == "WS-C3750-48TS-S"
    assert [inp.member_name(m) for m in inp.stack] == ["SW3", "SW3:2", "SW3:3"]
    assert inp.member_types == {1: T48, 2: T24, 3: T48}
    assert inp.unrenamed_types == frozenset({71})


def test_a_stackable_switch_on_its_own_isnt_a_stack() -> None:
    inp, _ = stack_input(stack_snapshot(member(1, master=True)))
    assert inp.stack == ()
    assert inp.serial == "FOC2"  # the facts'
    assert inp.model == "WS-C3750-48TS-S"


def test_without_switch_1_the_lowest_member_takes_the_hostname() -> None:
    inp, r = stack_input(stack_snapshot(member(2, master=True), member(3)))
    assert [inp.member_name(m) for m in inp.stack] == ["SW3", "SW3:3"]
    report = members_report(inp, r)
    assert "switch 1 isn't in the stack: switch 2 takes the name 'SW3'" in report.warnings[0]


def test_member_entities() -> None:
    inp, _ = stack_input(
        stack={2: {"position": 20}, 3: {"rack": "B-01"}}, position=22, face="front"
    )
    two, three = (e.device for e in stacks_.build_members(inp))
    assert (two.name, two.serial, two.vc_position, two.virtual_chassis.name) == (
        "SW3:2",
        "FOC2",
        2,
        "SW3",
    )
    assert not two.virtual_chassis.HasField("master")  # never sent with a master
    assert two.device_type.model == "Catalyst 3750-24TS"
    assert two.custom_fields["chassis_serial"].text == "FOC2"
    # Only a position: switch 1's rack and face.
    assert (two.rack.name, two.position, two.face) == ("A-12", 20, "front")
    assert (three.rack.name, three.HasField("position")) == ("B-01", False)


def test_the_hostname_device_joins_the_chassis() -> None:
    from netboxsync import devices

    inp, _ = stack_input()
    [entity] = devices.build(inp)
    d = entity.device
    assert (d.name, d.serial, d.vc_position, d.virtual_chassis.name) == ("SW3", "FOC1", 1, "SW3")
    assert d.device_type.model == "Catalyst 3750-48TS"
    assert devices.expected(inp)["virtual_chassis"] == "SW3"


def test_check_lists_the_new_chassis_and_members() -> None:
    inp, r = stack_input()
    report = members_report(inp, r)
    assert "virtual chassis 'SW3' with 3 members (D44)" in report.creates
    assert "stack switch 2: device 'SW3:2' (WS-C3750-24TS-S, chassis serial 'FOC2')" in (
        report.creates
    )
    # Diode adds a new member to the chassis only after creating it (D44).
    assert any(
        u.startswith("stack switch 2: its ports are renumbered to 2/x/x") for u in report.updates
    )


def test_a_missing_member_type_is_an_error() -> None:
    inp, r = stack_input(reader=netbox(device_types=[T48]))
    report = members_report(inp, r)
    assert any(
        "stack switch 2: device type Cisco 'WS-C3750-24TS-S' isn't in NetBox" in e
        for e in report.errors
    )


def test_existing_members_and_the_master() -> None:
    r = netbox(templates={70: {}, 71: {}})
    r.chassis = [VirtualChassisRecord(9, "SW3", 100, "SW3")]
    r.device_list = [
        record(id=100, name="SW3", chassis_serial="FOC1", virtual_chassis="SW3", vc_position=1),
        record(id=102, name="old-2", chassis_serial="FOC2", virtual_chassis="SW3", vc_position=2),
        record(id=109, name="SW3:9", chassis_serial="GONE", virtual_chassis="SW3", vc_position=9),
    ]
    inp, _ = stack_input(reader=r)
    report = members_report(inp, r)
    assert report.ok, report.errors
    assert "stack switch 2: #102 'old-2' in site 'NYC-DC01': rename from 'old-2'" in report.updates
    assert "virtual chassis 'SW3' master: SW3 -> SW3:2 (through the NetBox API, D44)" in (
        report.updates
    )
    assert "1 member(s) of virtual chassis 'SW3' aren't in the stack any more" in report.warnings[0]


def test_a_name_taken_by_another_device_is_an_error() -> None:
    r = netbox(templates={70: {}, 71: {}})
    r.device_list = [record(id=500, name="SW3:2", chassis_serial="OTHER")]
    inp, _ = stack_input(reader=r)
    assert any("already has the name 'SW3:2'" in e for e in members_report(inp, r).errors)


def test_placement_for_the_hostname_member_belongs_at_the_top() -> None:
    inp, r = stack_input(stack={1: {"position": 5}}, position=22, face="front")
    assert any("give its rack and position at the top" in e for e in members_report(inp, r).errors)


def test_members_mustnt_overlap_each_other() -> None:
    r = netbox(templates={70: {}, 71: {}})
    inp, _ = stack_input(reader=r, stack={2: {"position": 22}}, position=22, face="front")
    assert any(
        "stack members 'SW3' (U22) and 'SW3:2' (U22) overlap" in e
        for e in members_report(inp, r).errors
    )


def test_stack_placement_in_the_device_file(tmp_path: Any) -> None:
    import pytest

    from netboxsync.config import ConfigError

    base = "driver: cisco-ios\nhost: psm\nusername: u\nkey_file: k\nsite: S\nrole: r\n"
    path = tmp_path / "sw3.yaml"
    path.write_text(base + "stack:\n  2:\n    position: 20\n")
    with pytest.raises(ConfigError, match="stack switch 2: position needs a rack and a face"):
        load_device_file(path)
    path.write_text(base + "rack: R1\nposition: 22\nface: rear\nstack:\n  2:\n    position: 20\n")
    assert load_device_file(path).placement(2) == ("R1", 20, "rear")
    assert load_device_file(path).placement(3) == (None, None, None)


class Writer:
    def __init__(self) -> None:
        self.masters: list[tuple[int, int]] = []

    def set_master(self, chassis_id: int, device_id: int) -> None:
        self.masters.append((chassis_id, device_id))

    def rename_interfaces(self, renames: dict[int, str]) -> None:
        self.renames = renames


def test_the_master_is_set_through_the_api() -> None:
    r = netbox()
    inp, _ = stack_input(reader=r)
    assert stacks_.set_master(inp, r, None) == [
        "would make SW3:2 master of the new virtual chassis 'SW3'"
    ]
    r.chassis = [VirtualChassisRecord(9, "SW3", None, None)]
    r.device_list = [record(id=102, name="SW3:2", chassis_serial="FOC2")]
    writer = Writer()
    assert stacks_.set_master(inp, r, lambda: writer) == [
        "made SW3:2 master of virtual chassis 'SW3'"
    ]
    assert writer.masters == [(9, 102)]
    assert stacks_.verify_master(inp, r, 0) == ["virtual chassis 'SW3' master isn't SW3:2"]
    r.chassis = [VirtualChassisRecord(9, "SW3", 102, "SW3:2")]
    assert stacks_.set_master(inp, r, lambda: writer) == []
    assert stacks_.verify_master(inp, r, 0) == []


def test_verify_members() -> None:
    r = netbox()
    inp, _ = stack_input(reader=r)
    assert stacks_.verify_members(inp, r, timeout=0) == [
        "stack switch 2 (SW3:2) isn't in NetBox",
        "stack switch 3 (SW3:3) isn't in NetBox",
    ]
    r.device_list = [
        record(id=102, name="SW3:2", chassis_serial="FOC2", virtual_chassis="SW3", vc_position=2),
        record(id=103, name="SW3:3", chassis_serial="FOC3", virtual_chassis="SW3", vc_position=3),
    ]
    assert stacks_.verify_members(inp, r, timeout=0) == []


def test_every_members_model_is_imported() -> None:
    wanted = cli.wanted_types({"sw3": stack_snapshot()})
    assert wanted[("Cisco", "WS-C3750-48TS-S")] == ["sw3", "sw3 switch 3"]
    assert wanted[("Cisco", "WS-C3750-24TS-S")] == ["sw3 switch 2"]


def test_other_members_ports_wait_for_slice_3() -> None:
    from netboxsync import addresses, interfaces
    from netboxsync.netbox import CheckReport

    inp, r = stack_input()
    assert inp.owner("GigabitEthernet1/0/1") is None  # the hostname device's
    assert inp.owner("GigabitEthernet2/0/48") == 2
    assert inp.owner("Vlan10") is None
    assert inp.owner("Ethernet1/2/3") is None  # NX-OS naming
    names = {
        "GigabitEthernet1/0/1",
        "GigabitEthernet2/0/48",
    }
    snap = stack_snapshot()
    data = [
        *snap.getters["interfaces"].data,
        {
            "name": "GigabitEthernet2/0/48",
            "enabled": True,
            "oper_up": True,
            "link_status": "up",
            "protocol_status": "up",
        },
    ]
    snap.getters["interfaces"] = GetterResult(status=GetterStatus.OK, data=data)
    inp, r = stack_input(snap)
    assert {p.name for p in interfaces.plan(inp)} == names - {"GigabitEthernet2/0/48"}
    report = CheckReport()
    interfaces.check(inp, r, report)
    assert any("1 port(s) of other stack members aren't sent yet" in w for w in report.warnings)
    assert addresses.plan(inp) == []


def test_member_ports_named_for_another_position_are_renumbered() -> None:
    from netboxsync.netbox import InterfaceRecord

    def port(i: int, name: str) -> InterfaceRecord:
        return InterfaceRecord(i, name, "100base-tx", True, None, "", None)

    r = netbox()
    r.device_list = [
        record(id=100, name="SW3", chassis_serial="FOC1"),
        record(id=102, name="SW3:2", chassis_serial="FOC2"),
    ]
    r.interface_list = {
        100: [port(1, "FastEthernet1/0/5")],  # switch 1: right as it is
        102: [
            port(2, "FastEthernet1/0/5"),
            port(3, "GigabitEthernet1/0/1"),
            port(4, "FastEthernet0"),  # the management port: two numbers
            port(5, "GigabitEthernet2/0/2"),
        ],
    }
    inp, _ = stack_input(reader=r)
    assert stacks_.renumbering(inp, r) == {
        2: ("SW3:2", "FastEthernet1/0/5", "FastEthernet2/0/5"),
        3: ("SW3:2", "GigabitEthernet1/0/1", "GigabitEthernet2/0/1"),
    }
    assert stacks_.renumber_ports(inp, r, None) == [
        "would be: SW3:2: 2 port(s) renumbered (FastEthernet1/0/5 -> FastEthernet2/0/5, ...)"
    ]

    writer = Writer()
    stacks_.renumber_ports(inp, r, lambda: writer)
    assert writer.renames == {2: "FastEthernet2/0/5", 3: "GigabitEthernet2/0/1"}
    assert stacks_.verify_renumbered(inp, r, 0) == [
        "SW3:2: FastEthernet1/0/5 still isn't FastEthernet2/0/5",
        "SW3:2: GigabitEthernet1/0/1 still isn't GigabitEthernet2/0/1",
    ]
