"""import-types: library definitions written to NetBox as device types with templates."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from netboxsync import cli, netbox, netbox_write
from netboxsync.device_types import import_types, prepare
from netboxsync.library import Library, LibraryError, TypeDefinition, TypeSource
from netboxsync.netbox import DeviceTypeRecord, NetBoxError
from netboxsync.snapshot import write_snapshot
from tests.test_interfaces import snapshot as snapshot_with_fex
from tests.test_library import FILES, NEXUS_YAML, SHA, FakeGitHub
from tests.test_netbox_check import NETBOX, NEXUS, FakeNetBox
from tests.test_snapshot import make_snapshot

SWITCH_YAML = """\
manufacturer: Cisco
model: Catalyst 9300-24P
slug: cisco-c9300-24p
part_number: C9300-24P
u_height: 1
is_full_depth: true
airflow: front-to-rear
front_image: true
is_powered: true
console-ports:
  - name: con 0
    type: rj-45
power-ports:
  - name: PS-A
    type: iec-60320-c14
    maximum_draw: 715
power-outlets:
  - name: OUT-1
    type: iec-60320-c13
    power_port: PS-A
interfaces:
  - name: GigabitEthernet1/0/1
    type: 1000base-t
    poe_mode: pse
  - name: GigabitEthernet0/0
    type: 1000base-t
    mgmt_only: true
    bridge: GigabitEthernet1/0/1
module-bays:
  - name: Network Module
    position: '1'
    module_bay_types: [x]
rear-ports:
  - name: R1
    type: lc
    positions: 1
"""


def definition(text: str = SWITCH_YAML) -> TypeDefinition:
    return TypeDefinition("library@aaaaaaa Cisco/C9300-24P.yaml", yaml.safe_load(text))


class FakeWriter:
    def __init__(self, *, manufacturers: dict[str, int] | None = None, fail: str = "") -> None:
        self.manufacturers = manufacturers if manufacturers is not None else {"Cisco": 1}
        self.fail = fail
        self.next_id = 100
        self.types: dict[int, dict[str, Any]] = {}
        self.templates: dict[str, list[dict[str, Any]]] = {}
        self.deleted: list[int] = []
        self.renamed: dict[int, dict[str, str]] = {}

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def manufacturer_id(self, name: str) -> int | None:
        return self.manufacturers.get(name)

    def create_manufacturer(self, name: str, slug: str) -> int:
        self.manufacturers[name] = self._id()
        return self.manufacturers[name]

    def create_device_type(self, fields: dict[str, Any]) -> int:
        type_id = self._id()
        self.types[type_id] = fields
        return type_id

    def rename_interface_templates(self, type_id: int, renames: dict[str, str]) -> None:
        self.renamed[type_id] = renames

    def create_templates(self, endpoint: str, records: list[dict[str, Any]]) -> dict[str, int]:
        if endpoint == self.fail:
            raise NetBoxError(f"NetBox creating {endpoint} failed: bad type")
        self.templates[endpoint] = records
        return {r["name"]: self._id() for r in records}

    def delete_device_type(self, type_id: int) -> None:
        self.deleted.append(type_id)


class Source(TypeSource):
    """A TypeSource over fixed definitions, without a library."""

    def __init__(self, *defs: TypeDefinition) -> None:
        self.defs = list(defs)

    def find(self, manufacturer: str, part_number: str) -> TypeDefinition:
        for d in self.defs:
            if (d.manufacturer, d.part_number) == (manufacturer, part_number):
                return d
        raise LibraryError(f"{manufacturer} part number {part_number!r} isn't in the library")


def empty_netbox() -> FakeNetBox:
    return FakeNetBox({}, device_types=[])


def test_prepare_keeps_what_netbox_has_and_lists_what_it_drops() -> None:
    p = prepare(definition())
    assert p.fields == {
        "model": "Catalyst 9300-24P",
        "slug": "cisco-c9300-24p",
        "part_number": "C9300-24P",
        "u_height": 1,
        "is_full_depth": True,
        "airflow": "front-to-rear",
    }
    assert p.components["module-bays"] == [{"name": "Network Module", "position": "1"}]
    assert "bridge" not in p.components["interfaces"][1]
    # Images, is_powered and module_bay_types are dropped silently.
    assert p.dropped == ["1 rear ports", "interfaces field 'bridge'"]
    assert p.summary() == (
        "1 console ports, 1 power ports, 1 power outlets, 2 interfaces, 1 module bays"
    )


def test_import_writes_the_type_and_its_templates() -> None:
    writer = FakeWriter()
    report = import_types(
        {("Cisco", "C9300-24P"): []}, Source(definition()), empty_netbox(), writer
    )
    assert report.ok
    [(type_id, fields)] = writer.types.items()
    assert fields["manufacturer"] == 1
    assert fields["part_number"] == "C9300-24P"
    interfaces = writer.templates["interface_templates"]
    # A member port takes the stack placeholder (D44); the management port doesn't.
    assert [i["name"] for i in interfaces] == [
        "GigabitEthernet{vc_position:1}/0/1",
        "GigabitEthernet0/0",
    ]
    assert all(i["device_type"] == type_id for i in interfaces)
    assert interfaces[1]["mgmt_only"] is True
    # The outlet points at the power port (created after the console port).
    [outlet] = writer.templates["power_outlet_templates"]
    assert outlet["power_port"] == type_id + 2
    assert "1 rear ports" in report.warnings[0]
    assert report.imported == [
        "Cisco C9300-24P: 'Catalyst 9300-24P' from library@aaaaaaa Cisco/C9300-24P.yaml "
        "(1 console ports, 1 power ports, 1 power outlets, 2 interfaces, 1 module bays)"
    ]


def test_a_type_netbox_has_under_the_show_version_model_is_used() -> None:
    from tests.test_netbox_check import FakeNetBox

    short = DeviceTypeRecord(
        55,
        "Catalyst 3560E-48PD",
        "Cisco",
        1.0,
        True,
        part_number="WS-C3560E-48PD",
        interface_template_count=52,
    )
    reader = FakeNetBox({}, device_types=[short])
    writer = FakeWriter()
    report = import_types(
        {("Cisco", "WS-C3560E-48PD-S"): ["MK-POE"]},
        Source(),
        reader,
        writer,
        short_models={("Cisco", "WS-C3560E-48PD-S"): "WS-C3560E-48PD"},
    )
    assert report.ok
    assert writer.types == {}
    assert report.skipped == [
        "Cisco WS-C3560E-48PD-S: already in NetBox as #55 'Catalyst 3560E-48PD'"
    ]
    assert "set it to 'WS-C3560E-48PD-S' in NetBox" in report.warnings[0]
    # Without the fallback it's looked for in the library, and missing.
    assert not import_types({("Cisco", "WS-C3560E-48PD-S"): []}, Source(), reader, None).ok


def test_a_type_netbox_has_gets_its_templates_renamed_for_stacks() -> None:
    from tests.test_netbox_check import FakeNetBox

    c9300 = DeviceTypeRecord(
        60,
        "Catalyst 9300-24P",
        "Cisco",
        1.0,
        True,
        part_number="C9300-24P",
        interface_template_count=3,
    )
    reader = FakeNetBox(
        {},
        device_types=[c9300],
        templates={
            60: {
                "GigabitEthernet1/0/1": "1000base-t",
                "TenGigabitEthernet1/1/1": "10gbase-x-sfpp",
                "GigabitEthernet0/0": "1000base-t",
            }
        },
    )
    writer = FakeWriter()
    report = import_types({("Cisco", "C9300-24P"): ["stack1"]}, Source(), reader, writer)
    assert report.ok
    assert writer.renamed == {
        60: {
            "GigabitEthernet1/0/1": "GigabitEthernet{vc_position:1}/0/1",
            "TenGigabitEthernet1/1/1": "TenGigabitEthernet{vc_position:1}/1/1",
        }
    }
    assert report.renamed == [
        "Cisco C9300-24P: 2 interface template(s) renamed for stacks "
        "(GigabitEthernet1/0/1 -> GigabitEthernet{vc_position:1}/0/1, ...)"
    ]
    # A dry run says so and writes nothing; renamed names aren't renamed again.
    assert import_types({("Cisco", "C9300-24P"): []}, Source(), reader, None).renamed
    reader.templates[60] = {"GigabitEthernet{vc_position:1}/0/1": "1000base-t"}
    assert import_types({("Cisco", "C9300-24P"): []}, Source(), reader, None).renamed == []


def test_missing_manufacturer_is_created() -> None:
    writer = FakeWriter(manufacturers={})
    import_types({("Cisco", "C9300-24P"): []}, Source(definition()), empty_netbox(), writer)
    assert writer.manufacturers == {"Cisco": 101}


def test_dry_run_writes_nothing() -> None:
    report = import_types({("Cisco", "C9300-24P"): []}, Source(definition()), empty_netbox(), None)
    assert report.ok
    assert len(report.imported) == 1


def test_type_in_netbox_is_left_alone() -> None:
    writer = FakeWriter()
    report = import_types(
        {("Cisco", "N9K-C93180YC-EX"): []}, Source(), FakeNetBox({}, device_types=[NEXUS]), writer
    )
    assert report.ok
    assert report.skipped == ["Cisco N9K-C93180YC-EX: already in NetBox as #50 'Nexus 93180YC-EX'"]
    assert writer.types == {}


def test_type_in_netbox_without_interfaces_is_warned_about() -> None:
    bare = replace(NEXUS, interface_template_count=0)
    report = import_types(
        {("Cisco", "N9K-C93180YC-EX"): []}, Source(), FakeNetBox({}, device_types=[bare]), None
    )
    assert "has no interfaces" in report.warnings[0]


def test_failed_templates_remove_the_type() -> None:
    writer = FakeWriter(fail="interface_templates")
    report = import_types(
        {("Cisco", "C9300-24P"): []}, Source(definition()), empty_netbox(), writer
    )
    assert not report.ok
    assert "bad type" in report.errors[0]
    assert writer.deleted == list(writer.types)


def test_unknown_part_number_is_an_error_and_the_rest_continue() -> None:
    writer = FakeWriter()
    report = import_types(
        {("Cisco", "NOPE"): ["sw2", "sw1"], ("Cisco", "C9300-24P"): ["sw3"]},
        Source(definition()),
        empty_netbox(),
        writer,
    )
    assert report.errors == ["Cisco part number 'NOPE' isn't in the library (used by sw1, sw2)"]
    assert len(writer.types) == 1


def test_a_model_only_placeholders_want_may_be_missing() -> None:
    report = import_types(
        {("Cisco", "AIR-AP9999"): ["sw1 neighbour"]},
        Source(),
        empty_netbox(),
        None,
        optional={("Cisco", "AIR-AP9999")},
    )
    assert report.ok
    assert "its placeholders get the generic type" in report.skipped[0]


def test_long_device_lists_are_cut_short() -> None:
    devices = [f"sw{i:02}" for i in range(8)]
    report = import_types({("Cisco", "NOPE"): devices}, Source(), empty_netbox(), None)
    assert report.errors[0].endswith("(used by sw00, sw01, sw02, sw03, sw04 and 3 more)")


# -- through the CLI -----------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeNetBox, FakeWriter]:
    monkeypatch.chdir(tmp_path)
    reader = FakeNetBox(NETBOX.objects, device_types=[])
    writer = FakeWriter()
    github = FakeGitHub(FILES)
    monkeypatch.setattr(netbox.PynetboxReader, "from_env", classmethod(lambda cls: reader))
    monkeypatch.setattr(netbox_write.PynetboxWriter, "from_env", classmethod(lambda cls: writer))
    monkeypatch.setattr(
        cli,
        "Library",
        lambda ref, cache_dir: Library(ref, cache_dir=tmp_path / "cache", fetch=github),
    )
    return tmp_path, reader, writer


def test_import_types_takes_models_from_the_snapshots(
    cli_env: tuple[Path, FakeNetBox, FakeWriter],
) -> None:
    workdir, _, writer = cli_env
    write_snapshot(make_snapshot(), workdir / "snapshots")
    assert cli.main(["import-types"]) == cli.EXIT_OK
    [fields] = writer.types.values()
    assert fields["model"] == yaml.safe_load(NEXUS_YAML)["model"]
    assert writer.templates["interface_templates"][0]["name"] == "mgmt0"


def test_import_types_dry_run(cli_env: tuple[Path, FakeNetBox, FakeWriter]) -> None:
    _, _, writer = cli_env
    code = cli.main(["import-types", "--part-number", "CISCO1720", "--dry-run"])
    assert code == cli.EXIT_OK
    assert writer.types == {}


def test_import_types_unknown_part_number_fails(
    cli_env: tuple[Path, FakeNetBox, FakeWriter], caplog: pytest.LogCaptureFixture
) -> None:
    assert cli.main(["import-types", "--part-number", "N9K-X"]) == cli.EXIT_FAILED
    assert "--local-types" in caplog.text
    assert "used by" not in caplog.text


def test_import_types_names_the_devices_of_a_missing_model(
    cli_env: tuple[Path, FakeNetBox, FakeWriter],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workdir, _, _ = cli_env
    snapshot = make_snapshot()
    for label in ("sw1", "sw2"):
        write_snapshot(snapshot.model_copy(update={"device_label": label}), workdir / "snapshots")
    library_without_nexus = {"1720.yaml": FILES["1720.yaml"]}
    github = FakeGitHub(library_without_nexus)
    monkeypatch.setattr(
        cli, "Library", lambda ref, cache_dir: Library(ref, cache_dir=workdir / "c2", fetch=github)
    )
    assert cli.main(["import-types", "--dry-run"]) == cli.EXIT_FAILED
    assert (
        "'N9K-C93180YC-EX' (as the device reports it) isn't in the device type library"
        in caplog.text
    )
    assert "(used by sw1, sw2)" in caplog.text


def test_import_types_without_snapshots_is_an_input_error(
    cli_env: tuple[Path, FakeNetBox, FakeWriter],
) -> None:
    assert cli.main(["import-types"]) == cli.EXIT_INPUT


def test_import_types_pinned_commit(cli_env: tuple[Path, FakeNetBox, FakeWriter]) -> None:
    code = cli.main(["import-types", "--part-number", "CISCO1720", "--library-ref", SHA])
    assert code == cli.EXIT_OK


def test_import_types_includes_fex_models(
    cli_env: tuple[Path, FakeNetBox, FakeWriter], caplog: pytest.LogCaptureFixture
) -> None:
    workdir, _, writer = cli_env
    write_snapshot(snapshot_with_fex(), workdir / "snapshots")
    assert cli.main(["import-types"]) == cli.EXIT_FAILED  # the fake library has no FEX
    assert (
        "'N2K-C2248TP-1GE' (as the device reports it) isn't in the device type library"
        in caplog.text
    )
    assert "(used by sw1 FEX 105)" in caplog.text
    assert len(writer.types) == 1  # the switch itself was still imported


def test_a_file_found_by_name_is_imported_with_the_reported_part_number() -> None:
    found_by_name = TypeDefinition(
        "library@aaaaaaa Cisco/N2K-C2348TQ-10GE.yaml",
        {**yaml.safe_load(SWITCH_YAML), "part_number": "N2K-C2348TQ-10GE"},
        "N2K-C2348TQ-10GE",
        note="found by file name: ... has part_number 'N2K-C2348TQ'",
    )
    writer = FakeWriter()
    report = import_types(
        {("Cisco", "N2K-C2348TQ-10GE"): ["sw1 FEX 105"]},
        Source(found_by_name),
        empty_netbox(),
        writer,
    )
    assert report.ok
    [fields] = writer.types.values()
    assert fields["part_number"] == "N2K-C2348TQ-10GE"
    assert report.warnings[0] == (
        "Cisco N2K-C2348TQ-10GE: found by file name: ... has part_number 'N2K-C2348TQ' "
        "(used by sw1 FEX 105)"
    )


def test_import_types_for_given_devices_only(
    cli_env: tuple[Path, FakeNetBox, FakeWriter], caplog: pytest.LogCaptureFixture
) -> None:
    workdir, _, writer = cli_env
    write_snapshot(make_snapshot(), workdir / "snapshots")  # sw1
    other = make_snapshot().model_copy(update={"device_label": "sw2"})
    write_snapshot(other, workdir / "snapshots")
    for name in ("sw1", "ghost"):
        (workdir / f"{name}.yaml").write_text("not read\n")
    # sw2 has a snapshot but isn't asked for; ghost is asked for but has none.
    assert cli.main(["import-types", "sw1.yaml", "ghost.yaml"]) == cli.EXIT_FAILED
    assert len(writer.types) == 1
    assert "ghost: " in caplog.text
    assert "collect it first" in caplog.text
    assert "sw2" not in caplog.text


def test_import_types_devices_or_part_numbers(
    cli_env: tuple[Path, FakeNetBox, FakeWriter],
) -> None:
    workdir, _, _ = cli_env
    (workdir / "sw1.yaml").write_text("not read\n")
    assert cli.main(["import-types", "sw1.yaml", "--part-number", "X"]) == cli.EXIT_INPUT
