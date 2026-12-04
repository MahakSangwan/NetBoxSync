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
