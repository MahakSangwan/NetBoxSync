"""Slice 1: building the device entity, the device checks, and the read-back."""

from dataclasses import replace
from typing import Any

import pytest
from netsdk.cisco.ios import IOSFacts

from netboxsync import devices
from netboxsync.config import Creatable
from netboxsync.inputs import IngestInput
from netboxsync.netbox import CheckReport, DeviceRecord, DeviceTypeRecord, Ref
from netboxsync.snapshot import GetterResult, GetterStatus, Snapshot, dump_result
from tests.conftest import device_file
from tests.test_netbox_check import NETBOX, NEXUS, FakeNetBox
from tests.test_snapshot import make_snapshot

SERIAL = "FDO12345678"
HOSTNAME = "sw1.example.net"
MODEL = "N9K-C93180YC-EX"


def make_input(
    device_type: DeviceTypeRecord | None = NEXUS, snapshot: Snapshot | None = None, **df: Any
) -> IngestInput:
    return IngestInput(device_file(**df), snapshot or make_snapshot(), device_type)


def record(**overrides: Any) -> DeviceRecord:
    base: dict[str, Any] = {
        "id": 100,
        "name": HOSTNAME,
        "serial": SERIAL,
        "chassis_serial": SERIAL,
        "status": "active",
        "site_id": 10,
        "site": "NYC-DC01",
        "location": None,
        "rack_id": None,
        "rack": None,
        "position": None,
        "face": None,
        "role": "core-switch",
        "device_type_id": 50,
        "device_type": NEXUS.model,
        "platform": "Cisco NX-OS 9.3(9)",
    }
    base.update(overrides)
    return DeviceRecord(**base)


def netbox(
    devices_: list[DeviceRecord] | None = None,
    types: list[DeviceTypeRecord] | None = None,
    **kw: Any,
) -> FakeNetBox:
    return FakeNetBox(NETBOX.objects, devices=devices_, device_types=types, **kw)


def run_check(inp: IngestInput, reader: FakeNetBox) -> CheckReport:
    report = CheckReport()
    devices.check(inp, reader, report)
    return report


# -- building --------------------------------------------------------------


def test_device_entity() -> None:
    [entity] = devices.build(make_input(rack="A-12", location="Hall-A", position=30, face="front"))
    d = entity.device
    assert d.name == HOSTNAME
    assert d.serial == SERIAL
    assert d.custom_fields["chassis_serial"].text == SERIAL
    assert [t.name for t in d.tags] == ["netboxsync"]
    assert d.status == "active"
    assert d.role.name == "core-switch"
    assert d.site.name == "NYC-DC01"
    assert d.location.name == "Hall-A"
    assert (d.rack.name, d.rack.site.name, d.rack.location.name) == ("A-12", "NYC-DC01", "Hall-A")
    assert (d.position, d.face) == (30, "front")
    assert d.device_type.model == NEXUS.model
    assert d.device_type.part_number == MODEL
    assert d.device_type.manufacturer.name == "Cisco"
    assert d.platform.name == "Cisco NX-OS 9.3(9)"
    assert d.platform.manufacturer.name == "Cisco"
    assert d.platform.parent.name == "Cisco NX-OS"


def test_a_new_location_is_sent_with_its_slug() -> None:
    # Without one, Diode matches by the slug alone, in any site, and would
    # move another site's "Hall-A" here.
    [entity] = devices.build(make_input(location="Hall A (Row 2)", rack="R1"))
    d = entity.device
    assert (d.location.name, d.location.slug, d.location.site.name) == (
        "Hall A (Row 2)",
        "hall-a-row-2",
        "NYC-DC01",
    )
    assert not d.location.HasField("parent")
    assert d.rack.location.slug == "hall-a-row-2"


def test_an_existing_location_is_sent_as_netbox_has_it() -> None:
    path = (
        Ref(22, "Room-1", site_id=10, slug="nyc-room-1", parent_id=20),
        Ref(20, "Hall-A", site_id=10, slug="hall-a"),
    )
    inp = replace(make_input(location="Room-1"), location_path=path)
    [entity] = devices.build(inp)
    loc = entity.device.location
    assert (loc.name, loc.slug) == ("Room-1", "nyc-room-1")
    assert (loc.parent.name, loc.parent.slug, loc.parent.site.name) == (
        "Hall-A",
        "hall-a",
        "NYC-DC01",
    )
    assert not loc.parent.HasField("parent")


def test_location_path_walks_up_the_parents() -> None:
    objects = dict(NETBOX.objects)
    objects[Creatable.LOCATION] = [
        Ref(20, "Hall-A", site_id=10, slug="hall-a"),
        Ref(22, "Room-1", site_id=10, slug="room-1", parent_id=20),
        Ref(23, "Hall-A", site_id=11, slug="hall-a"),
    ]
    reader = FakeNetBox(objects)
    path = devices.location_path(device_file(location="Room-1"), reader)
    assert [r.id for r in path] == [22, 20]
    # Only the device's own site counts.
    assert devices.location_path(device_file(location="Hall-A"), reader)[0].id == 20
    assert devices.location_path(device_file(location="Hall-Z"), reader) == ()
    assert devices.location_path(device_file(), reader) == ()


def test_slugify_matches_django() -> None:
    assert devices.slugify("Hall-A") == "hall-a"
    assert devices.slugify("  Café / Floor_2 ") == "cafe-floor_2"


def test_unset_placement_and_type_details_are_not_sent() -> None:
    # Not sending a field leaves NetBox's value alone: the imported type is never changed.
    [entity] = devices.build(make_input())
    d = entity.device
    for name in ("location", "rack", "position", "face"):
        assert not d.HasField(name), name
    assert not d.site.HasField("region")
    for name in ("u_height", "is_full_depth", "airflow"):
        assert not d.device_type.HasField(name), name


def test_region_is_sent_with_the_site() -> None:
    [entity] = devices.build(make_input(region="US-East"))
    assert entity.device.site.region.name == "US-East"


def ios_snapshot() -> Snapshot:
    facts = IOSFacts(
        hostname="rtr1",
        vendor="Cisco",
        model="ISR4451-X/K9",
        serial_number="FGL1",
        os_version="17.9.4a",
    )
    return Snapshot(
        device_label="sw1",
        driver="cisco-ios",
        sdk_version="0.1.0",
        netboxsync_version="0.1.0",
        collected_at=make_snapshot().collected_at,
        getters={
            "facts": GetterResult(
                status=GetterStatus.OK, data=dump_result("cisco-ios", "facts", facts)
            )
        },
    )


def test_ios_xe_is_under_the_ios_family() -> None:
    [entity] = devices.build(make_input(snapshot=ios_snapshot(), driver="cisco-ios"))
    assert entity.device.platform.name == "Cisco IOS 17.9.4a"
    assert entity.device.platform.parent.name == "Cisco IOS"


# -- custom field ------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ([], "doesn't exist"),
        ([replace(FakeNetBox({}).custom_fields[0], unique=False)], "isn't unique"),
        (
            [replace(FakeNetBox({}).custom_fields[0], object_types=frozenset({"dcim.site"}))],
            "isn't on devices",
        ),
        ([replace(FakeNetBox({}).custom_fields[0], type="integer")], "not 'text'"),
    ],
)
def test_chassis_serial_field_must_be_set_up(fields: list[Any], message: str) -> None:
    report = run_check(make_input(), netbox(custom_fields=fields))
    assert len(report.errors) == 1
    assert message in report.errors[0]
    assert report.creates == []  # the other checks don't run


# -- device type -------------------------------------------------------------


def test_device_type_must_be_in_netbox() -> None:
    report = run_check(make_input(None), netbox(types=[]))
    assert not report.ok
    assert report.errors == [
        f"device type Cisco {MODEL!r} isn't in NetBox (looked up by part number); "
        "ingest imports it (import-types on its own), but not on a dry run or when the import "
        "failed"
    ]


def test_device_type_is_found_by_part_number_not_model() -> None:
    # A type Diode made in slice 1 had the part number as its model, and no part number.
    diode_made = DeviceTypeRecord(60, MODEL, "Cisco", 1.0, True)
    report = run_check(make_input(None), netbox(types=[diode_made]))
    assert "isn't in NetBox" in report.errors[0]


def test_device_type_of_another_manufacturer_does_not_count() -> None:
    report = run_check(make_input(None), netbox(types=[replace(NEXUS, manufacturer="Arista")]))
    assert "isn't in NetBox" in report.errors[0]


def test_two_types_with_the_part_number_is_an_error() -> None:
    report = run_check(make_input(None), netbox(types=[NEXUS, replace(NEXUS, id=61, model="X")]))
    assert "matches 2 device types" in report.errors[0]


def test_type_without_interfaces_is_warned_about() -> None:
    bare = replace(NEXUS, interface_template_count=0)
    report = run_check(make_input(bare), netbox(types=[bare]))
    assert report.ok
    assert "has no interfaces" in report.warnings[0]


# -- identity ----------------------------------------------------------------


def test_new_device_is_created() -> None:
    report = run_check(make_input(), netbox())
    assert report.ok
    assert report.creates == [f"device {HOSTNAME!r} (chassis serial {SERIAL!r})"]


def test_same_device_is_updated() -> None:
    report = run_check(make_input(), netbox([record()]))
    assert report.ok
    assert report.creates == []
    assert report.updates == [f"device {HOSTNAME!r} (#100 {HOSTNAME!r} in site 'NYC-DC01')"]


def test_rename_updates_the_device_with_that_serial() -> None:
    report = run_check(make_input(), netbox([record(name="old-sw1")]))
    assert report.ok
    assert report.updates == [
        f"device {HOSTNAME!r} (#100 'old-sw1' in site 'NYC-DC01'): rename from 'old-sw1'"
    ]


def test_move_to_another_site() -> None:
    report = run_check(make_input(), netbox([record(site_id=11, site="SFO-DC01")]))
    assert report.ok
    assert "move from site 'SFO-DC01'" in report.updates[0]


def test_new_chassis_under_a_known_name() -> None:
    report = run_check(make_input(), netbox([record(chassis_serial="OLD1", serial="OLD1")]))
    assert report.ok
    assert "chassis serial changes from 'OLD1' to 'FDO12345678'" in report.updates[0]


def test_name_and_serial_on_different_devices_is_an_error() -> None:
    reader = netbox([record(chassis_serial="OLD1"), record(id=101, name="other")])
    report = run_check(make_input(), reader)
    assert not report.ok
    assert "#100" in report.errors[0]
    assert "#101" in report.errors[0]


def test_name_differing_only_by_case_with_another_serial_is_an_error() -> None:
    report = run_check(make_input(), netbox([record(name=HOSTNAME.upper(), chassis_serial="X")]))
    assert not report.ok
    assert "differs only by case" in report.errors[0]


def test_case_change_of_a_known_serial_is_a_rename() -> None:
    report = run_check(make_input(), netbox([record(name=HOSTNAME.upper())]))
    assert report.ok
    assert "rename from" in report.updates[0]


def test_new_site_has_no_devices_by_name() -> None:
    report = run_check(make_input(site="BOS-DC01", create=["site"]), netbox())
    assert report.creates == [f"device {HOSTNAME!r} (chassis serial {SERIAL!r})"]


# -- rack space --------------------------------------------------------------

RACK: dict[str, Any] = {"rack": "A-12", "location": "Hall-A", "face": "front"}
TYPES = [
    NEXUS,
    DeviceTypeRecord(51, "BIG", "Cisco", 4.0, True),
    DeviceTypeRecord(52, "HALF", "Cisco", 1.0, False),
    DeviceTypeRecord(53, "PANEL", "Cisco", 0.0, False),
]


def in_rack(position: float, type_id: int = 50, face: str = "front", **kw: Any) -> DeviceRecord:
    defaults: dict[str, Any] = {
        "id": 200 + int(position * 2),
        "name": f"other-{position:g}",
        "chassis_serial": f"S{position:g}",
        "rack_id": 30,
        "rack": "A-12",
        "position": position,
        "face": face,
        "device_type_id": type_id,
    }
    defaults.update(kw)
    return record(**defaults)


def rack_check(position: float, others: list[DeviceRecord], **kw: Any) -> CheckReport:
    return run_check(make_input(position=position, **RACK, **kw), netbox(others, TYPES))


def test_free_units() -> None:
    assert rack_check(30, [in_rack(29), in_rack(31), in_rack(32)]).ok


def test_occupied_unit_is_an_error() -> None:
    report = rack_check(30, [in_rack(30)])
    assert not report.ok
    assert report.errors == [
        "rack 'A-12' U30 (1U, front) overlaps #260 'other-30' in site 'NYC-DC01' at U30 (1U, front)"
    ]


def test_tall_device_below_reaches_up() -> None:
    report = rack_check(30, [in_rack(27, type_id=51)])  # U27-30
    assert "at U27 (4U, front)" in report.errors[0]


def test_half_depth_devices_share_a_unit_on_opposite_faces() -> None:
    half = replace(NEXUS, is_full_depth=False)
    other = [in_rack(30, type_id=52, face="rear")]
    assert run_check(make_input(half, position=30, **RACK), netbox(other, TYPES)).ok
    # Ours is full depth (NetBox's type says so): it takes both faces.
    assert not rack_check(30, other).ok


def test_our_height_comes_from_the_netbox_type() -> None:
    tall = replace(NEXUS, u_height=3.0)
    report = run_check(make_input(tall, position=30, **RACK), netbox([in_rack(32)], TYPES))
    assert "U30 (3U, front)" in report.errors[0]


def test_zero_height_and_unpositioned_devices_take_no_space() -> None:
    assert rack_check(
        30, [in_rack(30, type_id=53), record(id=300, name="loose", chassis_serial="L", rack_id=30)]
    ).ok


def test_the_device_itself_is_not_in_the_way() -> None:
    assert rack_check(30, [in_rack(30, id=100, chassis_serial=SERIAL, name=HOSTNAME)]).ok


def test_new_rack_is_not_checked_for_space() -> None:
    report = run_check(
        make_input(rack="C-01", position=1, face="front", create=["rack"]), netbox([in_rack(1)])
    )
    assert report.ok


def short_rack(**rack: Any) -> FakeNetBox:
    objects = dict(NETBOX.objects)
    objects[Creatable.RACK] = [Ref(30, "A-12", site_id=10, location_id=20, **rack)]
    return FakeNetBox(objects, device_types=TYPES)


def test_the_device_must_fit_in_the_rack() -> None:
    reader = short_rack(u_height=24, starting_unit=1)
    assert run_check(make_input(position=24, **RACK), reader).ok
    report = run_check(make_input(position=25, **RACK), reader)
    assert report.errors == [
        "position U25 is outside rack 'A-12': it has 24U, U1-U24, so a 1U device can go at U1-U24"
    ]


def test_a_tall_device_must_fit_below_the_top() -> None:
    big = replace(NEXUS, u_height=4.0)
    reader = short_rack(u_height=24, starting_unit=1)
    assert run_check(make_input(big, position=21, **RACK), reader).ok  # U21-24
    report = run_check(make_input(big, position=22, **RACK), reader)
    assert "so a 4U device can go at U1-U21" in report.errors[0]


def test_the_rack_starting_unit_counts() -> None:
    reader = short_rack(u_height=10, starting_unit=5)  # U5-U14
    assert run_check(make_input(position=14, **RACK), reader).ok
    assert not run_check(make_input(position=4, **RACK), reader).ok
    assert not run_check(make_input(position=15, **RACK), reader).ok


def test_a_rack_that_doesnt_say_and_a_new_rack_have_42_units() -> None:
    # NETBOX's A-12 has no height recorded: NetBox's default.
    assert rack_check(42, []).ok
    assert "it has 42U, U1-U42" in rack_check(43, []).errors[0]
    new = make_input(rack="C-01", position=43, face="front", create=["rack"])
    report = run_check(new, netbox())
    assert report.errors == [
        "position U43 is outside new rack 'C-01' (NetBox's default): it has 42U, U1-U42, "
        "so a 1U device can go at U1-U42"
    ]


# -- verifying ---------------------------------------------------------------


def test_expected_leaves_out_what_isnt_sent() -> None:
    want = devices.expected(make_input())
    assert want == {
        "name": HOSTNAME,
        "serial": SERIAL,
        "chassis_serial": SERIAL,
        "status": "active",
        "site": "NYC-DC01",
        "role": "core-switch",
        "device_type": NEXUS.model,
        "platform": "Cisco NX-OS 9.3(9)",
    }


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Appearing(FakeNetBox):
    """A NetBox where the device shows up after `polls` reads."""

    def __init__(self, polls: int, device: DeviceRecord) -> None:
        super().__init__({})
        self.polls, self.device = polls, device

    def devices(self, **kw: Any) -> list[DeviceRecord]:
        self.polls -= 1
        return [self.device] if self.polls < 0 else []


def test_verify_waits_for_diode() -> None:
    clock = Clock()
    reader = Appearing(2, record())
    result = devices.verify(make_input(), reader, sleep=clock.sleep, clock=clock)
    assert result.ok
    assert clock.now == 6.0


def test_verify_reports_differences_after_the_timeout() -> None:
    clock = Clock()
    reader = Appearing(0, record(platform="Cisco NX-OS 9.3(8)"))
    result = devices.verify(make_input(), reader, timeout=10, sleep=clock.sleep, clock=clock)
    assert not result.ok
    assert result.differences == {"platform": ("Cisco NX-OS 9.3(9)", "Cisco NX-OS 9.3(8)")}
    assert clock.now >= 10


def test_verify_device_never_appears() -> None:
    clock = Clock()
    result = devices.verify(
        make_input(), Appearing(1000, record()), timeout=9, sleep=clock.sleep, clock=clock
    )
    assert result.device is None
    assert not result.ok


def test_edited_serial_is_warned_about() -> None:
    report = run_check(make_input(), netbox([record(serial="TYPO1")]))
    assert report.ok
    assert report.warnings == [
        f"device {HOSTNAME!r}: serial in NetBox is 'TYPO1', the device reports {SERIAL!r}; "
        "it will be overwritten"
    ]


def test_chassis_swap_is_not_also_a_serial_warning() -> None:
    report = run_check(make_input(), netbox([record(chassis_serial="OLD1", serial="OLD1")]))
    assert report.warnings == []
