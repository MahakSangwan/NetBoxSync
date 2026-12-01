"""Slice 4: VRFs, IP addresses and the primary IP (D6, D32)."""

from ipaddress import IPv4Interface, IPv6Interface
from typing import Any

import pytest
from netsdk.core import IPAddress

from netboxsync import addresses, ingest
from netboxsync.inputs import IngestInput
from netboxsync.netbox import (
    CheckReport,
    InterfaceRecord,
    IPAddressRecord,
    NetBoxError,
    VRFRecord,
)
from netboxsync.netbox_write import NETBOX_WRITE_TOKEN_ENV
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, FakeNetBox
from tests.test_snapshot import make_snapshot

ADDRESSES = [
    IPAddress(interface="mgmt0", address=IPv4Interface("10.0.0.5/24"), vrf="management"),
    IPAddress(interface="mgmt0", address=IPv6Interface("2001:db8::5/64"), vrf="management"),
    IPAddress(interface="mgmt0", address=IPv6Interface("fe80::1/64"), vrf="management"),
    IPAddress(interface="Vlan10", address=IPv4Interface("10.1.0.1/24"), vrf="default"),
    IPAddress(interface="Vlan10", address=IPv4Interface("10.1.1.1/24"), secondary=True),
]


def snapshot(addrs: list[IPAddress] | None = None) -> Snapshot:
    return make_snapshot(
        ip_addresses=GetterResult(
            status=GetterStatus.OK,
            data=dump_result("cisco-nxos", "ip_addresses", ADDRESSES if addrs is None else addrs),
        )
    )


def make_input(snap: Snapshot | None = None, **df: Any) -> IngestInput:
    return IngestInput(device_file(**df), snap or snapshot())


def on(address: str, device_id: int | None = 100, **kw: Any) -> IPAddressRecord:
    values: dict[str, Any] = {
        "id": 900,
        "address": address,
        "vrf": None,
        "role": None,
        "device_id": device_id,
        "device": "sw1.example.net" if device_id == 100 else "sw9" if device_id else None,
        "interface": "Vlan10" if device_id else None,
    }
    values.update(kw)
    return IPAddressRecord(**values)


def run_check(inp: IngestInput, ips: list[IPAddressRecord] | None = None, **kw: Any) -> CheckReport:
    reader = FakeNetBox(NETBOX.objects, devices=[record()], ip_addresses=ips or [], **kw)
    report = CheckReport()
    addresses.check(inp, reader, report)
    return report


# -- planning and building ---------------------------------------------------


def test_plan() -> None:
    planned = addresses.plan(make_input())
    assert [(a.address, a.interface, a.vrf, a.secondary) for a in planned] == [
        ("10.0.0.5/24", "mgmt0", "management", False),
        ("2001:db8::5/64", "mgmt0", "management", False),
        # fe80::1 is link-local: left out
        ("10.1.0.1/24", "Vlan10", None, False),  # "default" is the global table
        ("10.1.1.1/24", "Vlan10", None, True),
    ]


def test_entities() -> None:
    entities = [e.ip_address for e in addresses.build(make_input())]
    mgmt = entities[0]
    assert mgmt.address == "10.0.0.5/24"
    assert mgmt.vrf.name == "management"
    assert mgmt.assigned_object_interface.name == "mgmt0"
    assert mgmt.assigned_object_interface.device.name == "sw1.example.net"
    assert [t.name for t in mgmt.tags] == ["netboxsync"]
    assert not mgmt.HasField("role")
    assert not entities[2].HasField("vrf")
    assert entities[3].role == "secondary"


def test_failed_getter_skips_both_slices() -> None:
    failed = GetterResult(status=GetterStatus.ERROR, error_type="X", error="boom")
    inp = make_input(make_snapshot(ip_addresses=failed))
    assert addresses.build(inp) == []
    assert addresses.build_primary(inp) == []
    report = run_check(inp)
    assert report.ok
    assert report.warnings == [
        "IP addresses weren't collected (error); the IP address and primary IP slices are skipped"
    ]


# -- checking ----------------------------------------------------------------


def test_new_and_known_addresses() -> None:
    report = run_check(make_input(), [on("10.1.0.1/24")])
    assert report.ok
    assert report.creates == ["3 IP address(es)", "VRF(s) management, enforce_unique off (D33)"]
    assert report.updates == [
        "1 IP address(es) already in NetBox",
        "VRFs (shared by name): management",
        "primary IP: 10.0.0.5/24, 2001:db8::5/64 on mgmt0",
    ]


def test_address_on_another_device_is_an_error() -> None:
    report = run_check(make_input(), [on("10.1.0.1/24", device_id=7)])
    assert not report.ok
    assert report.errors[0].startswith(
        "address 10.1.0.1/24 (global) on Vlan10 is already #900 on sw9 Vlan10: Diode would "
        "move it to this device"
    )


def test_same_address_in_another_vrf_is_not_a_conflict() -> None:
    report = run_check(make_input(), [on("10.1.0.1/24", device_id=7, vrf="tenant-a")])
    assert report.ok


def test_unassigned_address_is_adopted() -> None:
    report = run_check(make_input(), [on("10.1.0.1/24", device_id=None)])
    assert report.ok
    assert "1 IP address(es) already in NetBox" in report.updates


def test_same_address_twice_on_the_device() -> None:
    addrs = [
        IPAddress(interface="mgmt0", address=IPv4Interface("10.0.0.5/24")),
        IPAddress(interface="Vlan10", address=IPv4Interface("10.0.0.5/32")),
    ]
    report = run_check(make_input(snapshot(addrs)))
    assert "address 10.0.0.5 (global) is on 2 interfaces of this device" in report.errors[0]


def test_address_on_an_interface_the_device_did_not_list() -> None:
    addrs = [IPAddress(interface="Loopback9", address=IPv4Interface("10.9.9.9/32"))]
    report = run_check(make_input(snapshot(addrs), management_interface="Loopback9"))
    assert report.errors == [
        "addresses on interfaces the device didn't list among its interfaces: Loopback9"
    ]


def test_addresses_gone_from_the_device_are_warned_about() -> None:
    report = run_check(make_input(), [on("10.2.0.1/24", interface="Vlan20")])
    assert report.warnings == [
        "1 address(es) on sw1.example.net in NetBox aren't on the device any more and are "
        "left as they are (prune, D26): 10.2.0.1/24 Vlan20"
    ]


# -- primary IP (D6) ---------------------------------------------------------


def test_primary_is_mgmt0_by_default() -> None:
    p = addresses.primary(make_input())
    assert p is not None
    assert (p.interface, p.ip4 and p.ip4.address, p.ip6 and p.ip6.address) == (
        "mgmt0",
        "10.0.0.5/24",
        "2001:db8::5/64",
    )


def test_management_interface_wins_and_skips_secondaries() -> None:
    p = addresses.primary(make_input(management_interface="Vlan10"))
    assert p is not None
    assert p.ip4 is not None
    assert p.ip4.address == "10.1.0.1/24"
    assert p.ip6 is None


def test_no_primary_is_an_error_listing_the_candidates() -> None:
    addrs = [IPAddress(interface="Vlan10", address=IPv4Interface("10.1.0.1/24"))]
    report = run_check(make_input(snapshot(addrs)))
    assert report.errors == [
        "no primary IP: no management_interface in the device file and mgmt0 has no address. "
        "Set management_interface to one of: Vlan10"
    ]


def test_configured_management_interface_without_an_address() -> None:
    report = run_check(make_input(management_interface="loopback0"))
    assert "management_interface 'loopback0' has no address" in report.errors[0]


def test_primary_entity() -> None:
    [entity] = addresses.build_primary(make_input())
    d = entity.device
    assert d.name == "sw1.example.net"
    assert (d.primary_ip4.address, d.primary_ip4.vrf.name) == ("10.0.0.5/24", "management")
    assert d.primary_ip4.assigned_object_interface.name == "mgmt0"
    assert d.primary_ip6.address == "2001:db8::5/64"
    for field in ("role", "status", "device_type", "platform"):
        assert not d.HasField(field), field


# -- verifying ---------------------------------------------------------------


def applied(inp: IngestInput) -> list[IPAddressRecord]:
    return [
        on(a.address, vrf=a.vrf, interface=a.interface, role="secondary" if a.secondary else None)
        for a in addresses.plan(inp)
    ]


def test_verify_matches() -> None:
    inp = make_input()
    reader = FakeNetBox(NETBOX.objects, devices=[record()], ip_addresses=applied(inp))
    assert addresses.verify(inp, reader, timeout=0) == []


def test_verify_differences() -> None:
    inp = make_input()
    ips = applied(inp)
    ips[0] = on("10.0.0.5/16", vrf="management", interface="mgmt0")
    ips[3] = on("10.1.1.1/24", interface="Vlan10")
    del ips[1]
    reader = FakeNetBox(NETBOX.objects, devices=[record()], ip_addresses=ips)
    assert addresses.verify(inp, reader, timeout=0) == [
        "address 10.0.0.5 has mask 10.0.0.5/16, expected 10.0.0.5/24",
        "address 2001:db8::5/64 (management) isn't on the device",
        "address 10.1.1.1/24 role is None, expected 'secondary'",
    ]


def test_verify_primary() -> None:
    inp = make_input()
    unset = FakeNetBox(NETBOX.objects, devices=[record()])
    assert addresses.verify_primary(inp, unset, timeout=0) == [
        "device primary_ip4 is None, expected '10.0.0.5/24'",
        "device primary_ip6 is None, expected '2001:db8::5/64'",
    ]
    done = FakeNetBox(
        NETBOX.objects,
        devices=[record(primary_ip4="10.0.0.5/24", primary_ip6="2001:db8::5/64")],
    )
    assert addresses.verify_primary(inp, done, timeout=0) == []


def test_slices_run_in_order() -> None:
    assert [s.name for s in ingest.SLICES] == [
        "devices",
        "interfaces",
        "MAC addresses",
        "primary MACs",
        "VRFs",
        "shared IP addresses",
        "IP addresses",
        "primary IP",
    ]
    # On hold (D35): built and tested, not run.
    assert [s.name for s in ingest.ON_HOLD] == ["VLANs", "switchports"]


def test_reader_looks_addresses_up_in_batches() -> None:
    from types import SimpleNamespace

    from netboxsync.netbox import ADDRESS_BATCH, PynetboxReader

    calls: list[list[str]] = []

    def filter_(**kw: Any) -> list[Any]:
        calls.append(kw["address"])
        return []

    api = SimpleNamespace(ipam=SimpleNamespace(ip_addresses=SimpleNamespace(filter=filter_)))
    hosts = [f"10.0.{n // 256}.{n % 256}" for n in range(2 * ADDRESS_BATCH + 20)]
    assert PynetboxReader(api).ip_addresses(addresses=[*hosts, hosts[0]]) == []
    assert [len(c) for c in calls] == [ADDRESS_BATCH, ADDRESS_BATCH, 20]


# -- shared addresses (D33) --------------------------------------------------

PAIRED: dict[str, Any] = {"shares_addresses_with": ["OOB-CORE"]}


def on_oob(address: str, **kw: Any) -> IPAddressRecord:
    return on(address, device_id=7, device="OOB-CORE", id=500, **kw)


def test_device_file_lists_the_other_device() -> None:
    assert device_file(**PAIRED).shares_addresses_with == frozenset({"OOB-CORE"})


def test_address_on_a_listed_device_is_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NETBOX_WRITE_TOKEN_ENV, "x")
    report = run_check(make_input(**PAIRED), [on_oob("10.1.0.1/24")])
    assert report.ok, report.errors
    assert (
        "1 address(es) shared with OOB-CORE, written through the NetBox API with the write "
        "token, not Diode (D33): 10.1.0.1/24 Vlan10"
    ) in report.updates


def test_listed_devices_match_ignoring_case(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NETBOX_WRITE_TOKEN_ENV, "x")
    inp = make_input(shares_addresses_with=["oob-core"])
    assert run_check(inp, [on_oob("10.1.0.1/24")]).ok


def test_shared_addresses_need_the_write_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NETBOX_WRITE_TOKEN_ENV, raising=False)
    report = run_check(make_input(**PAIRED), [on_oob("10.1.0.1/24")])
    assert report.errors == [
        f"shared addresses are written with {NETBOX_WRITE_TOKEN_ENV}, which isn't set"
    ]


def test_a_device_not_listed_is_still_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NETBOX_WRITE_TOKEN_ENV, "x")
    report = run_check(make_input(**PAIRED), [on("10.1.0.1/24", device_id=8, device="OTHER")])
    assert not report.ok
    assert "already #900 on OTHER Vlan10" in report.errors[0]
    assert "shares_addresses_with (D33)" in report.errors[0]


def test_a_shared_primary_ip_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(NETBOX_WRITE_TOKEN_ENV, "x")
    report = run_check(make_input(**PAIRED), [on_oob("10.0.0.5/24", vrf="management")])
    assert report.errors == [
        "primary IP 10.0.0.5/24 is shared with another device: Diode would set the other "
        "device's copy (D33). Use a management address of its own"
    ]


def test_find_shared() -> None:
    reader = FakeNetBox(
        NETBOX.objects,
        devices=[record()],
        ip_addresses=[
            on_oob("10.1.0.1/24"),
            on_oob("10.1.1.1/24", vrf="tenant-a"),  # another VRF: not shared
            on("10.0.0.5/24", vrf="management"),  # this device's own copy
        ],
    )
    assert addresses.find_shared(make_input(**PAIRED), reader) == {("10.1.0.1", None)}
    assert addresses.find_shared(make_input(), reader) == frozenset()  # nothing listed


def shared_input(**df: Any) -> IngestInput:
    return IngestInput(
        device_file(**PAIRED, **df),
        snapshot(),
        shared_addresses=frozenset({("10.1.0.1", None), ("10.1.1.1", None)}),
    )


def test_shared_addresses_are_not_sent_to_diode() -> None:
    sent = [e.ip_address.address for e in addresses.build(shared_input())]
    assert sent == ["10.0.0.5/24", "2001:db8::5/64"]


class FakeWriter:
    def __init__(self, duplicate: bool = False) -> None:
        self.duplicate = duplicate
        self.created: list[dict[str, Any]] = []
        self.updated: list[tuple[int, dict[str, Any]]] = []

    def create_ip_address(self, fields: dict[str, Any]) -> int:
        if self.duplicate:
            raise NetBoxError(
                "NetBox creating IP address 10.1.0.1/24 failed: {'address': ['Duplicate IP "
                "address found in global table: 10.1.0.1/24']}"
            )
        self.created.append(fields)
        return 1000 + len(self.created)

    def update_ip_address(self, address_id: int, fields: dict[str, Any]) -> None:
        self.updated.append((address_id, fields))


VLAN10 = InterfaceRecord(31, "Vlan10", "virtual", True, None, "", None)


def shared_reader(ips: list[IPAddressRecord]) -> FakeNetBox:
    return FakeNetBox(
        NETBOX.objects, devices=[record()], interfaces={100: [VLAN10]}, ip_addresses=ips
    )


def test_write_creates_this_devices_copy() -> None:
    writer = FakeWriter()
    reader = shared_reader([on_oob("10.1.0.1/24"), on_oob("10.1.1.1/24")])
    assert addresses.write_shared(shared_input(), reader, lambda: writer) == [
        "shared address 10.1.0.1/24 (global) on Vlan10 created (#1001)",
        "shared address 10.1.1.1/24 (global) on Vlan10 created (#1002)",
    ]
    assert writer.created[0] == {
        "address": "10.1.0.1/24",
        "vrf": None,
        "assigned_object_type": "dcim.interface",
        "assigned_object_id": 31,
        "tags": [{"name": "netboxsync"}],
    }
    assert writer.created[1]["role"] == "secondary"
    assert writer.updated == []


def test_write_fixes_only_what_differs() -> None:
    writer = FakeWriter()
    reader = shared_reader(
        [
            on("10.1.0.1/24"),  # already right
            on("10.1.1.1/16", id=901, interface="Vlan99"),
        ]
    )
    assert addresses.write_shared(shared_input(), reader, lambda: writer) == [
        "shared address 10.1.1.1/24 (global) on Vlan10 updated "
        "(#901: address, assigned_object_type, assigned_object_id, role)"
    ]
    assert writer.created == []
    assert writer.updated == [
        (
            901,
            {
                "address": "10.1.1.1/24",
                "assigned_object_type": "dcim.interface",
                "assigned_object_id": 31,
                "role": "secondary",
            },
        )
    ]


def test_write_dry_run_writes_nothing() -> None:
    reader = shared_reader([on("10.1.1.1/16", id=901)])
    assert addresses.write_shared(shared_input(), reader, None) == [
        "shared address 10.1.0.1/24 (global) on Vlan10 would be created",
        "shared address 10.1.1.1/24 (global) on Vlan10 would be updated (#901: address, role)",
    ]


def test_write_nothing_shared_needs_no_writer() -> None:
    def no_writer() -> FakeWriter:
        raise AssertionError("the write token wasn't needed")

    assert addresses.write_shared(make_input(), shared_reader([]), no_writer) == []


def test_write_explains_netbox_uniqueness() -> None:
    with pytest.raises(NetBoxError, match="ENFORCE_GLOBAL_UNIQUE turned off"):
        addresses.write_shared(shared_input(), shared_reader([]), lambda: FakeWriter(True))


def test_verify_splits_shared_from_the_rest() -> None:
    inp = shared_input()
    planned = addresses.plan(inp)
    only_shared = [
        on(a.address, interface=a.interface, role="secondary" if a.secondary else None)
        for a in planned
        if a.vrf is None
    ]
    reader = FakeNetBox(NETBOX.objects, devices=[record()], ip_addresses=only_shared)
    assert addresses.verify(inp, reader, timeout=0, shared=True) == []
    assert addresses.verify(inp, reader, timeout=0) == [
        "address 10.0.0.5/24 (management) isn't on the device",
        "address 2001:db8::5/64 (management) isn't on the device",
    ]


# -- VRFs (D33) ----------------------------------------------------------------


def test_vrfs_are_sent_with_enforce_unique_off() -> None:
    [entity] = addresses.build_vrfs(make_input())
    assert entity.vrf.name == "management"
    assert entity.vrf.HasField("enforce_unique")  # false is sent, not left unset
    assert entity.vrf.enforce_unique is False
    assert not entity.vrf.tags


def test_check_reports_vrfs_to_turn_off_and_duplicates() -> None:
    report = run_check(make_input(), vrfs=[VRFRecord(3, "management", True)])
    assert "VRF(s) management: enforce_unique turned off (D33)" in report.updates
    assert report.ok
    two = [VRFRecord(3, "management", False), VRFRecord(4, "management", False)]
    report = run_check(make_input(), vrfs=two)
    assert "NetBox has 2 VRFs named 'management': VRFs are one per name (D32)" in report.errors


def test_verify_vrfs() -> None:
    def verify(*vrfs: VRFRecord) -> list[str]:
        reader = FakeNetBox(NETBOX.objects, vrfs=list(vrfs))
        return addresses.verify_vrfs(make_input(), reader, timeout=0)

    assert verify(VRFRecord(3, "management", False)) == []
    assert verify(VRFRecord(3, "management", True)) == [
        "VRF 'management' still has enforce_unique on"
    ]
    assert verify() == ["VRF 'management': 0 in NetBox, expected 1"]
