"""Slice 4: VRFs, IP addresses and the primary IP (D6, D32)."""

from ipaddress import IPv4Interface, IPv6Interface
from typing import Any

from netsdk.core import IPAddress

from netboxsync import addresses, ingest
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, IPAddressRecord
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
    assert report.creates == ["3 IP address(es)"]
    assert report.updates == [
        "1 IP address(es) already in NetBox",
        "VRFs (shared by name, created if missing): management",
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
        "IP addresses",
        "primary IP",
    ]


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
