"""MAC addresses and primary MACs."""

import pytest
from netsdk.cisco.nxos import NXOSInterface

from netboxsync import macs
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, InterfaceRecord, MACAddressRecord
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_devices import record
from tests.test_netbox_check import NETBOX, FakeNetBox
from tests.test_snapshot import make_snapshot

SYSTEM_MAC = "00:11:22:33:44:55"


def snapshot(ifaces: list[NXOSInterface] | None = None) -> Snapshot:
    ifaces = ifaces or [
        NXOSInterface(name="mgmt0", enabled=True, oper_up=True, mac_address="aa:bb:cc:dd:ee:01"),
        NXOSInterface(name="Ethernet1/1", enabled=True, oper_up=True),  # reports none
        NXOSInterface(name="Vlan10", enabled=True, oper_up=True, mac_address=SYSTEM_MAC),
        NXOSInterface(name="Vlan20", enabled=True, oper_up=True, mac_address=SYSTEM_MAC),
        NXOSInterface(name="Null0", enabled=True, oper_up=True, mac_address=SYSTEM_MAC),
    ]
    return make_snapshot(
        interfaces=GetterResult(
            status=GetterStatus.OK, data=dump_result("cisco-nxos", "interfaces", ifaces)
        )
    )


def make_input(snap: Snapshot | None = None) -> IngestInput:
    return IngestInput(device_file(), snap or snapshot())


PLANNED = [
    ("mgmt0", "AA:BB:CC:DD:EE:01"),
    ("Vlan10", SYSTEM_MAC),
    ("Vlan20", SYSTEM_MAC),  # the same system MAC: one object per SVI
]


def test_plan() -> None:
    assert [(m.interface, m.mac) for m in macs.plan(make_input())] == PLANNED


@pytest.mark.parametrize("raw", ["aabb.ccdd.eeff", "AA-BB-CC-DD-EE-FF", "aa:bb:cc:dd:ee:ff"])
def test_normalise(raw: str) -> None:
    assert macs.normalise(raw) == "AA:BB:CC:DD:EE:FF"


def test_normalise_refuses_garbage() -> None:
    with pytest.raises(ValueError, match="not a MAC address"):
        macs.normalise("aa:bb")


def test_no_interfaces_no_macs() -> None:
    failed = GetterResult(status=GetterStatus.ERROR, error_type="X", error="boom")
    inp = make_input(make_snapshot(interfaces=failed))
    assert macs.build(inp) == []
    assert macs.build_primary(inp) == []


def test_entities() -> None:
    [first, *_] = [e.mac_address for e in macs.build(make_input())]
    assert first.mac_address == "AA:BB:CC:DD:EE:01"
    assert first.assigned_object_interface.name == "mgmt0"
    assert first.assigned_object_interface.device.name == "sw1.example.net"
    assert first.assigned_object_interface.device.site.name == "NYC-DC01"
    assert [t.name for t in first.tags] == ["netboxsync"]


def test_primary_entities_send_nothing_else() -> None:
    [first, *_] = [e.interface for e in macs.build_primary(make_input())]
    assert first.name == "mgmt0"
    assert first.primary_mac_address.mac_address == "AA:BB:CC:DD:EE:01"
    assert first.primary_mac_address.assigned_object_interface.name == "mgmt0"
    for field in ("enabled", "mtu", "mode", "description"):
        assert not first.HasField(field), field
    assert first.type == ""
    assert not first.tags


def run_check(have: list[MACAddressRecord]) -> CheckReport:
    reader = FakeNetBox(NETBOX.objects, devices=[record()], macs={100: have})
    report = CheckReport()
    macs.check(make_input(), reader, report)
    return report


def test_check_counts_and_warns_about_stale_macs() -> None:
    report = run_check(
        [
            MACAddressRecord(1, "AA:BB:CC:DD:EE:01", "mgmt0"),
            MACAddressRecord(2, "AA:BB:CC:DD:EE:99", "Ethernet1/1"),
        ]
    )
    assert report.ok
    assert report.creates == ["2 MAC address(es)"]
    assert report.updates == [
        "1 MAC address(es) already in NetBox",
        "primary MAC set on 3 interface(s)",
    ]
    assert report.warnings == [
        "1 MAC address(es) on sw1.example.net in NetBox aren't on the device any more and are "
        "left as they are (prune, D26): AA:BB:CC:DD:EE:99 Ethernet1/1"
    ]


def test_verify() -> None:
    inp = make_input()
    done = [MACAddressRecord(n, mac, iface) for n, (iface, mac) in enumerate(PLANNED)]
    reader = FakeNetBox(NETBOX.objects, devices=[record()], macs={100: done[:2]})
    assert macs.verify(inp, reader, timeout=0) == [f"MAC address {SYSTEM_MAC} isn't on Vlan20"]
    reader.mac_list = {100: done}
    assert macs.verify(inp, reader, timeout=0) == []


def test_verify_primary() -> None:
    def iface(name: str, mac: str | None) -> InterfaceRecord:
        return InterfaceRecord(1, name, None, True, None, "", None, primary_mac=mac)

    inp = make_input()
    found = [iface(name, mac) for name, mac in PLANNED]
    found[2] = iface("Vlan20", None)
    reader = FakeNetBox(NETBOX.objects, devices=[record()], interfaces={100: found})
    assert macs.verify_primary(inp, reader, timeout=0) == [
        f"interface Vlan20 primary MAC is None, expected {SYSTEM_MAC!r}"
    ]
