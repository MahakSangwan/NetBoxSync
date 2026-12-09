"""IOS switch stacks (D44): template names."""

import pytest

from netboxsync import stacks


@pytest.mark.parametrize(
    ("name", "renamed"),
    [
        ("GigabitEthernet1/0/1", "GigabitEthernet{vc_position:1}/0/1"),
        ("TenGigabitEthernet1/1/4", "TenGigabitEthernet{vc_position:1}/1/4"),
        ("TwentyFiveGigE1/1/1", "TwentyFiveGigE{vc_position:1}/1/1"),
        ("GigabitEthernet0/0", "GigabitEthernet0/0"),  # the management port
        ("GigabitEthernet2/0/1", "GigabitEthernet2/0/1"),  # only a first 1
        ("Ethernet1/1/3", "Ethernet1/1/3"),  # NX-OS and FEX types (D30)
        ("Ethernet1/49", "Ethernet1/49"),
        ("mgmt0", "mgmt0"),
        ("GigabitEthernet{vc_position:1}/0/1", "GigabitEthernet{vc_position:1}/0/1"),
    ],
)
def test_member_ports_take_the_placeholder(name: str, renamed: str) -> None:
    assert stacks.template_name(name) == renamed


def test_names_resolve_as_netbox_resolves_them() -> None:
    name = "GigabitEthernet{vc_position:1}/0/1"
    assert stacks.resolve(name) == "GigabitEthernet1/0/1"  # standalone: the fallback
    assert stacks.resolve(name, 1) == "GigabitEthernet1/0/1"
    assert stacks.resolve(name, 3) == "GigabitEthernet3/0/1"
    assert stacks.resolve("Gi{vc_position}/0/1") == "Gi0/0/1"  # no fallback: 0
    assert stacks.resolve("GigabitEthernet0/0", 3) == "GigabitEthernet0/0"


def test_a_standalone_device_reads_renamed_templates_as_before() -> None:
    from netboxsync import ingest
    from tests.conftest import device_file
    from tests.test_netbox_check import NEXUS, FakeNetBox
    from tests.test_snapshot import make_snapshot

    renamed = {"Ethernet1/1": "25gbase-x-sfp28", "GigabitEthernet{vc_position:1}/0/1": "1000base-t"}
    reader = FakeNetBox({}, device_types=[NEXUS], templates={NEXUS.id: renamed})
    inp = ingest.resolve(device_file(), make_snapshot(), reader)
    assert inp.interface_view is not None
    assert set(inp.interface_view.templates) == {"Ethernet1/1", "GigabitEthernet1/0/1"}


# -- the device's model (D29) -------------------------------------------------


class Snap:
    """Just what model_of reads."""

    def __init__(self, **getters: object) -> None:
        self.getters = getters

    def status(self, getter: str) -> object:
        from netboxsync.snapshot import GetterStatus

        return GetterStatus.OK if self.getters.get(getter) is not None else None

    def get(self, getter: str) -> object:
        return self.getters[getter]


def facts(model: str = "WS-C3750-24TS", serial: str = "FOC1234") -> object:
    from types import SimpleNamespace

    return SimpleNamespace(model=model, serial_number=serial)


def test_the_model_is_the_full_product_id() -> None:
    from typing import Any, cast

    from netsdk.cisco.ios import IOSStackMember
    from netsdk.core import InventoryItem

    from netboxsync.inputs import model_of

    def member(number: int, model: str, master: bool) -> IOSStackMember:
        return IOSStackMember(
            number=number, model=model, serial_number=f"S{number}", master=master, ready=True
        )

    stack = [member(1, "WS-C3750-48TS-S", False), member(2, "WS-C3750-24TS-S", True)]
    inventory = [
        InventoryItem(name="1", part_id="WS-C3750-24TS-S", serial_number="FOC1234"),
        InventoryItem(name="GigabitEthernet1/0/25", part_id="GLC-T", serial_number="X1"),
    ]
    # show version's `cisco WS-C3750-24TS (...)` line leaves off "-S".
    # A stack's device is its lowest-numbered switch, whoever is master (D44).
    assert model_of(cast(Any, Snap(facts=facts(), stack_members=stack))) == "WS-C3750-48TS-S"
    assert model_of(cast(Any, Snap(facts=facts(), stack_members=stack[1:]))) == ("WS-C3750-24TS-S")
    assert model_of(cast(Any, Snap(facts=facts(), inventory=inventory))) == "WS-C3750-24TS-S"
    assert model_of(cast(Any, Snap(facts=facts()))) == "WS-C3750-24TS"
    # An inventory item with another serial isn't the chassis.
    assert model_of(cast(Any, Snap(facts=facts(serial="OTHER"), inventory=inventory))) == (
        "WS-C3750-24TS"
    )


def test_a_type_with_the_older_shorter_part_number_is_still_found() -> None:
    from dataclasses import replace
    from typing import Any, cast

    from netsdk.core import InventoryItem

    from netboxsync import devices
    from netboxsync.inputs import IngestInput
    from netboxsync.netbox import CheckReport
    from netboxsync.snapshot import GetterResult, GetterStatus, dump_result
    from tests.conftest import device_file
    from tests.test_netbox_check import NEXUS, FakeNetBox
    from tests.test_snapshot import make_snapshot

    serial = make_snapshot().get("facts").serial_number
    inventory = [InventoryItem(name="Chassis", part_id="N9K-C93180YC-EX-X", serial_number=serial)]
    snap = make_snapshot(
        inventory=GetterResult(
            status=GetterStatus.OK, data=dump_result("cisco-nxos", "inventory", inventory)
        )
    )
    inp = IngestInput(device_file(), snap)
    assert inp.model == "N9K-C93180YC-EX-X"
    reader = FakeNetBox({}, device_types=[NEXUS])  # part number N9K-C93180YC-EX
    assert devices.netbox_device_types(inp, reader) == [NEXUS]
    # import-types uses the same fallback, so it doesn't look in the library.
    from netboxsync import cli

    vendor = snap.get("facts").vendor
    assert cli.short_models({"sw": snap}) == {(vendor, "N9K-C93180YC-EX-X"): "N9K-C93180YC-EX"}
    report = CheckReport()
    devices._check_device_type(inp, reader, report)
    assert report.ok
    assert "the inventory says 'N9K-C93180YC-EX-X'" in report.warnings[0]
    # The type keeps its own part number.
    [entity] = devices.build(replace(inp, device_type=NEXUS))
    assert entity.device.device_type.part_number == "N9K-C93180YC-EX"
    assert cast(Any, NEXUS).part_number == "N9K-C93180YC-EX"
