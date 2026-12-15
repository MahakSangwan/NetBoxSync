"""HSRP groups as NetBox FHRP groups (D48)."""

from ipaddress import IPv4Address, IPv6Address
from typing import Any

import pytest
from netsdk.cisco.nxos import NXOSHSRPGroup

from netboxsync import fhrp
from netboxsync.inputs import IngestInput
from netboxsync.netbox import (
    CheckReport,
    FHRPAssignmentRecord,
    FHRPGroupRecord,
    NetBoxError,
    _fhrp_assignment,
    _ip_address,
)
from netboxsync.netbox_write import NETBOX_WRITE_TOKEN_ENV
from netboxsync.snapshot import GetterResult, GetterStatus
from tests.conftest import device_file
from tests.test_addresses import ADDRESSES, VLAN10, on, snapshot
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, FakeNetBox


def group(group_id: int, *vips: str, priority: int | None = 110, **kw: Any) -> NXOSHSRPGroup:
    return NXOSHSRPGroup(
        interface=kw.pop("interface", "Vlan10"),
        group_id=group_id,
        virtual_addresses=tuple(IPv6Address(v) if ":" in v else IPv4Address(v) for v in vips),
        priority=priority,
        active=True,
        name=kw.pop("name", f"hsrp-Vlan10-{group_id}"),
        **kw,
    )


GROUPS = [
    group(10, "10.1.0.254"),
    group(11, "10.1.0.253", "10.1.1.253"),  # a secondary in the secondary subnet
    group(20),  # no virtual address yet
    group(30, "2001:db8::1"),
    group(40, "192.168.9.1"),  # not in Vlan10's subnets
]


def make(groups: list[NXOSHSRPGroup] | None = None, status: str = "ok") -> IngestInput:
    snap = snapshot()
    if status == "ok":
        result = GetterResult(
            status=GetterStatus.OK,
            data=[g.model_dump(mode="json") for g in (GROUPS if groups is None else groups)],
        )
        snap.getters["hsrp_groups"] = result
    elif status == "not_supported":
        snap.getters["hsrp_groups"] = GetterResult(
            status=GetterStatus.NOT_SUPPORTED, error="HSRP is not enabled"
        )
    return IngestInput(device_file(), snap)


def netbox(ips: list[Any] | None = None) -> FakeNetBox:
    return FakeNetBox(
        NETBOX.objects, devices=[record()], interfaces={100: [VLAN10]}, ip_addresses=ips or []
    )


def vip(address: str, group_id: int = 5, **kw: Any) -> Any:
    return on(address, device_id=None, id=kw.pop("id", 700), fhrp_group_id=group_id, **kw)


class FakeWriter:
    def __init__(self) -> None:
        self.groups: list[dict[str, Any]] = []
        self.group_updates: list[tuple[int, dict[str, Any]]] = []
        self.ips: list[dict[str, Any]] = []
        self.ip_updates: list[tuple[int, dict[str, Any]]] = []
        self.assignments: list[dict[str, Any]] = []
        self.assignment_updates: list[tuple[int, dict[str, Any]]] = []

    def create_ip_address(self, fields: dict[str, Any]) -> int:
        self.ips.append(fields)
        return 2000 + len(self.ips)

    def update_ip_address(self, address_id: int, fields: dict[str, Any]) -> None:
        self.ip_updates.append((address_id, fields))

    def create_fhrp_group(self, fields: dict[str, Any]) -> int:
        self.groups.append(fields)
        return 60 + len(self.groups)

    def update_fhrp_group(self, group_id: int, fields: dict[str, Any]) -> None:
        self.group_updates.append((group_id, fields))

    def create_fhrp_assignment(self, fields: dict[str, Any]) -> int:
        self.assignments.append(fields)
        return 80 + len(self.assignments)

    def update_fhrp_assignment(self, assignment_id: int, fields: dict[str, Any]) -> None:
        self.assignment_updates.append((assignment_id, fields))


def test_plan_takes_prefix_lengths_from_the_interface() -> None:
    p = fhrp.plan(make())
    assert [(g.group_id, g.addresses, g.vrf, g.priority) for g in p.groups] == [
        (10, ("10.1.0.254/24",), None, 110),
        (11, ("10.1.0.253/24", "10.1.1.253/24"), None, 110),
    ]
    assert p.skipped == (
        "HSRP 20 on Vlan10: no virtual address configured or learned yet",
        "HSRP 30 on Vlan10: IPv6 only, not supported yet",
        "HSRP 40 on Vlan10: virtual address 192.168.9.1 isn't in any of Vlan10's subnets; "
        "group left out",
    )


def test_a_new_group_is_created_with_its_address_and_assignment() -> None:
    writer = FakeWriter()
    done = fhrp.write(make([GROUPS[0]]), netbox(), lambda: writer)
    assert writer.groups == [
        {
            "protocol": "hsrp",
            "group_id": 10,
            "name": "hsrp-Vlan10-10",
            "tags": [{"name": "netboxsync"}],
        }
    ]
    assert writer.ips == [
        {
            "address": "10.1.0.254/24",
            "vrf": None,
            "role": "hsrp",
            "tags": [{"name": "netboxsync"}],
            "assigned_object_type": "ipam.fhrpgroup",
            "assigned_object_id": 61,
        }
    ]
    assert writer.assignments == [
        {"group": 61, "interface_type": "dcim.interface", "interface_id": 31, "priority": 110}
    ]
    assert done[0] == "FHRP group for HSRP 10 on Vlan10 (10.1.0.254/24) created (#61)"


def test_the_peer_joins_the_group_found_by_its_virtual_address() -> None:
    reader = netbox([vip("10.1.0.254/24", role="hsrp")])
    reader.fhrp_group_list = [FHRPGroupRecord(5, "hsrp", 10, "")]
    reader.fhrp_assignment_list = [FHRPAssignmentRecord(1, 5, 999, "sw2", "Vlan10", 100)]
    writer = FakeWriter()
    fhrp.write(make([GROUPS[0]]), reader, lambda: writer)
    assert writer.groups == []
    assert writer.ips == []
    assert writer.ip_updates == []
    assert writer.group_updates == [(5, {"name": "hsrp-Vlan10-10"})]  # it had none
    assert writer.assignments == [
        {"group": 5, "interface_type": "dcim.interface", "interface_id": 31, "priority": 110}
    ]
    # Read back: complete.
    reader.fhrp_assignment_list.append(FHRPAssignmentRecord(2, 5, 31, "sw1", "Vlan10", 110))
    assert fhrp.verify(make([GROUPS[0]]), reader, timeout=0) == []


def test_a_name_is_not_overwritten_and_priority_is_fixed() -> None:
    reader = netbox([vip("10.1.0.254/24", role="hsrp")])
    reader.fhrp_group_list = [FHRPGroupRecord(5, "hsrp", 10, "GW-USERS")]
    reader.fhrp_assignment_list = [FHRPAssignmentRecord(2, 5, 31, "sw1", "Vlan10", 90)]
    writer = FakeWriter()
    fhrp.write(make([GROUPS[0]]), reader, lambda: writer)
    assert writer.group_updates == []
    assert writer.assignment_updates == [(2, {"priority": 110})]
    report = CheckReport()
    fhrp.check(make([GROUPS[0]]), reader, report)
    assert any("named 'GW-USERS', this device says 'hsrp-Vlan10-10'" in w for w in report.warnings)
    assert "1 FHRP group assignment priority(ies)" in report.updates


def test_an_unassigned_address_is_adopted() -> None:
    reader = netbox([on("10.1.0.254/24", device_id=None, id=701)])
    writer = FakeWriter()
    fhrp.write(make([GROUPS[0]]), reader, lambda: writer)
    assert writer.ip_updates == [
        (
            701,
            {"role": "hsrp", "assigned_object_type": "ipam.fhrpgroup", "assigned_object_id": 61},
        )
    ]


@pytest.mark.parametrize(
    ("existing", "message"),
    [
        (vip("10.1.0.254/24"), "is the virtual address of NetBox's FHRP group #5 (hsrp 99)"),
        (on("10.1.0.254/24", device="sw9", device_id=9), "is on sw9 Vlan10, not a virtual"),
    ],
)
def test_conflicts_are_errors_and_nothing_is_written(existing: Any, message: str) -> None:
    reader = netbox([existing])
    reader.fhrp_group_list = [FHRPGroupRecord(5, "hsrp", 99, "")]
    report = CheckReport()
    fhrp.check(make([GROUPS[0]]), reader, report)
    assert any(message in e for e in report.errors), report.errors
    with pytest.raises(NetBoxError, match=r"10\.1\.0\.254"):
        fhrp.write(make([GROUPS[0]]), reader, FakeWriter)


def test_check_counts_and_needs_the_write_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NETBOX_WRITE_TOKEN_ENV, raising=False)
    report = CheckReport()
    fhrp.check(make(), netbox(), report)
    assert report.creates == [
        "2 FHRP group(s)",
        "3 HSRP virtual address(es)",
        "2 FHRP group assignment(s)",
    ]
    assert "3 HSRP group(s) or address(es) left out (D48)" in report.warnings[0]
    assert any(NETBOX_WRITE_TOKEN_ENV in e for e in report.errors)
    monkeypatch.setenv(NETBOX_WRITE_TOKEN_ENV, "x")
    report = CheckReport()
    fhrp.check(make(), netbox(), report)
    assert report.ok


def test_assignments_no_longer_on_the_device_are_warned_about() -> None:
    reader = netbox()
    reader.fhrp_assignment_list = [FHRPAssignmentRecord(3, 8, 31, "sw1", "Vlan10", 100)]
    report = CheckReport()
    fhrp.check(make([]), reader, report)
    assert (
        "1 FHRP group assignment(s) in NetBox aren't on the device any more" in (report.warnings[0])
    )


def test_not_supported_is_quiet_and_an_old_snapshot_is_warned_about() -> None:
    report = CheckReport()
    fhrp.check(make(status="not_supported"), netbox(), report)
    assert report.ok
    assert not report.warnings
    fhrp.check(make(status="missing"), netbox(), report)
    assert "collect again" in report.warnings[0]


def test_dry_run_writes_nothing() -> None:
    done = fhrp.write(make([GROUPS[0]]), netbox(), None)
    assert done == [
        "FHRP group for HSRP 10 on Vlan10 (10.1.0.254/24) would be created",
        "virtual address 10.1.0.254/24 (global) would be created",
        "Vlan10 would be assigned to HSRP 10 on Vlan10 (10.1.0.254/24), priority 110",
    ]


def test_netbox_records_are_read() -> None:
    ip = _ip_address(
        {
            "id": 1,
            "address": "10.1.0.254/24",
            "vrf": None,
            "role": {"value": "hsrp"},
            "assigned_object_type": "ipam.fhrpgroup",
            "assigned_object_id": 5,
            "assigned_object": {"id": 5, "name": "", "group_id": 10},
        }
    )
    assert ip.fhrp_group_id == 5
    assert ip.interface is None
    a = _fhrp_assignment(
        {
            "id": 2,
            "group": {"id": 5},
            "interface_type": "dcim.interface",
            "interface_id": 31,
            "interface": {"id": 31, "name": "Vlan10", "device": {"id": 100, "name": "sw1"}},
            "priority": 110,
        }
    )
    assert a == FHRPAssignmentRecord(2, 5, 31, "sw1", "Vlan10", 110)


_ = ADDRESSES
