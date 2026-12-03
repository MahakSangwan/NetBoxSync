"""`ingest` as one run over many devices: collect, import types, check, ingest (D36)."""

# ruff: noqa: F811 - pytest fixtures imported from test_diode_and_cli

import io
import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from netboxsync import cli
from netboxsync.collect import CollectError
from netboxsync.config import ConfigError
from netboxsync.snapshot import Snapshot
from tests.test_diode_and_cli import (  # noqa: F401
    DEVICE_YAML,
    fake_library,
    fake_netbox,
    workdir,
)
from tests.test_library import NEXUS_YAML
from tests.test_netbox_check import FakeNetBox
from tests.test_snapshot import make_snapshot

pytestmark = pytest.mark.usefixtures("fake_library")


@pytest.fixture(autouse=True)
def info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


@pytest.fixture
def devices(workdir: Path) -> Path:
    folder = workdir / "devices"
    folder.mkdir()
    for name in ("sw2", "sw1", "sw3"):
        (folder / f"{name}.yaml").write_text(DEVICE_YAML)
    (folder / "notes.txt").write_text("not a device")
    return folder


@pytest.fixture
def collected(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collection without SSH: records who was collected; sw3 is unreachable."""
    seen: list[str] = []

    def collect(device: Any, driver: Any, label: str) -> Snapshot:
        seen.append(label)
        if label == "sw3":
            raise CollectError(f"{label}: DeviceConnectionError: timed out")
        return make_snapshot().model_copy(update={"device_label": label})

    monkeypatch.setattr(cli, "open_device", lambda device_file, log_dir: None)
    monkeypatch.setattr(cli, "collect", collect)
    return seen


# -- which devices ---------------------------------------------------------------


def test_files_keep_their_order_and_directories_are_alphabetical(devices: Path) -> None:
    extra = devices.parent / "core.yaml"
    extra.write_text(DEVICE_YAML)
    found = cli.device_paths([extra, devices])
    assert [p.name for p in found] == ["core.yaml", "sw1.yaml", "sw2.yaml", "sw3.yaml"]


def test_a_device_named_twice_is_refused(devices: Path) -> None:
    (devices.parent / "sw1.yaml").write_text(DEVICE_YAML)
    with pytest.raises(ConfigError, match="both device 'sw1'"):
        cli.device_paths([devices.parent / "sw1.yaml", devices])


def test_the_same_file_twice_runs_once(devices: Path) -> None:
    sw1 = devices / "sw1.yaml"
    assert cli.device_paths([sw1, sw1]) == [sw1]


def test_missing_paths_and_empty_directories_are_input_errors(workdir: Path) -> None:
    (workdir / "empty").mkdir()
    assert cli.main(["ingest", "empty", "--dry-run"]) == cli.EXIT_INPUT
    assert cli.main(["ingest", "nope.yaml", "--dry-run"]) == cli.EXIT_INPUT


def test_snapshot_file_needs_one_device_and_no_collect(devices: Path) -> None:
    code = cli.main(["ingest", str(devices), "--no-collect", "--snapshot", "x.json"])
    assert code == cli.EXIT_INPUT
    assert cli.main(["ingest", "sw1.yaml", "--snapshot", "x.json"]) == cli.EXIT_INPUT


def test_workers_must_be_positive(workdir: Path) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--workers", "0"]) == cli.EXIT_INPUT


# -- the run -------------------------------------------------------------------


def test_a_device_that_fails_doesnt_stop_the_others(
    devices: Path,
    fake_netbox: FakeNetBox,
    collected: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    code = cli.main(["ingest", str(devices), "--dry-run"])
    assert code == cli.EXIT_FAILED
    assert sorted(collected) == ["sw1", "sw2", "sw3"]
    assert (devices.parent / "snapshots" / "sw1").is_dir()
    assert "sw1: dry run" in caplog.text
    assert "sw2: dry run" in caplog.text
    summary = caplog.text[caplog.text.index("summary: 3 device(s)") :]
    lines = [line for line in summary.splitlines() if "  sw" in line]
    assert "sw1" in lines[0]
    assert "ingested" in lines[0]
    assert "sw3" in lines[2]
    assert "failed at collect (1 error(s), 0 warning(s))" in lines[2]
    assert "1 of 3 device(s) failed" in summary


def test_a_bad_device_file_is_skipped(
    devices: Path, fake_netbox: FakeNetBox, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    (devices / "sw2.yaml").write_text("driver: cisco-ios\n")
    assert cli.main(["ingest", str(devices), "--dry-run"]) == cli.EXIT_INPUT
    assert sorted(collected) == ["sw1", "sw3"]
    assert "sw1: dry run" in caplog.text
    assert "failed at device file" in caplog.text


def test_collects_several_at_once(
    devices: Path, fake_netbox: FakeNetBox, collected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: set[int] = set()
    barrier = threading.Barrier(3, timeout=5)

    def open_device(device_file: Any, log_dir: Any) -> None:
        threads.add(threading.get_ident())
        barrier.wait()  # all three at once, or this times out

    monkeypatch.setattr(cli, "open_device", open_device)
    cli.main(["ingest", str(devices), "--dry-run", "--workers", "3"])
    assert len(threads) == 3


def test_no_collect_uses_the_latest_snapshots(
    workdir: Path, fake_netbox: FakeNetBox, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_OK
    assert collected == []
    assert "sw1: using snapshot" in caplog.text


def test_missing_types_are_imported_for_the_run(
    workdir: Path,
    fake_netbox: FakeNetBox,
    collected: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_netbox.type_list = []
    # A dry run imports nothing, so the check still fails; the import is listed.
    assert cli.main(["ingest", "sw1.yaml", "--dry-run"]) == cli.EXIT_FAILED
    assert "would import Cisco N9K-C93180YC-EX" in caplog.text
    assert "using local device types" not in caplog.text
    assert "failed at check" in caplog.text


def test_local_types_in_device_types_are_used_by_default(
    workdir: Path,
    fake_netbox: FakeNetBox,
    collected: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_netbox.type_list = []
    (workdir / "device-types").mkdir()
    (workdir / "device-types" / "nexus.yaml").write_text(NEXUS_YAML)
    cli.main(["ingest", "sw1.yaml", "--dry-run"])
    assert "using local device types in ./device-types" in caplog.text
    line = next(x for x in caplog.text.splitlines() if "would import" in x)
    assert "nexus.yaml" in line


def test_no_check_skips_the_import(
    workdir: Path, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--dry-run", "--no-check"]) == cli.EXIT_OK
    assert "import" not in caplog.text


# -- colour ----------------------------------------------------------------------


def record(level: int) -> logging.LogRecord:
    return logging.LogRecord("netboxsync", level, __file__, 1, "sw1: %s", ("x",), None)


def test_warnings_are_yellow_and_errors_red() -> None:
    fmt = cli.ColourFormatter("%(message)s")
    assert fmt.format(record(logging.INFO)) == "sw1: x"
    assert fmt.format(record(logging.WARNING)) == f"{cli.YELLOW}sw1: x{cli.RESET}"
    assert fmt.format(record(logging.ERROR)) == f"{cli.RED}sw1: x{cli.RESET}"


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_colour_only_on_a_terminal_without_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert cli.use_colour(Terminal())
    assert not cli.use_colour(io.StringIO())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not cli.use_colour(Terminal())


# -- collect and check over many devices ----------------------------------------


def test_collect_takes_a_directory(
    devices: Path, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert cli.main(["collect", str(devices), "--workers", "2"]) == cli.EXIT_FAILED
    assert sorted(collected) == ["sw1", "sw2", "sw3"]
    assert (devices.parent / "snapshots" / "sw2").is_dir()
    summary = caplog.text[caplog.text.index("summary: 3 device(s)") :]
    assert "sw1                      collected" in summary
    assert "sw3                      failed at collect" in summary


def test_collect_workers_must_be_positive(devices: Path) -> None:
    assert cli.main(["collect", str(devices), "--workers", "0"]) == cli.EXIT_INPUT


def test_check_carries_on_past_a_failing_device(
    workdir: Path, fake_netbox: FakeNetBox, caplog: pytest.LogCaptureFixture
) -> None:
    from netboxsync.snapshot import write_snapshot

    write_snapshot(
        make_snapshot().model_copy(update={"device_label": "sw2"}), workdir / "snapshots"
    )
    (workdir / "sw2.yaml").write_text(DEVICE_YAML.replace("NYC-DC01", "NOWHERE"))
    (workdir / "sw3.yaml").write_text(DEVICE_YAML)  # no snapshot: the file only
    assert cli.main(["check", "sw2.yaml", "sw1.yaml", "sw3.yaml"]) == cli.EXIT_FAILED
    summary = caplog.text[caplog.text.index("summary: 3 device(s)") :]
    lines = [line for line in summary.splitlines() if "  sw" in line]
    assert "sw2" in lines[0]
    assert "failed at check" in lines[0]
    assert "sw1                      checked" in lines[1]
    assert "sw3                      checked" in lines[2]
    assert "checking the device file only" in caplog.text


def test_check_snapshot_file_needs_one_device(devices: Path) -> None:
    assert cli.main(["check", str(devices), "--snapshot", "x.json"]) == cli.EXIT_INPUT


# -- --check-hostname (D43) -------------------------------------------------------


def test_check_hostname_fails_a_device_named_otherwise(
    devices: Path, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    # Every fake device reports hostname sw1.example.net.
    (devices.parent / "netboxsync.yaml").write_text("domains: [example.net]\n")
    code = cli.main(["collect", str(devices), "--check-hostname"])
    assert code == cli.EXIT_FAILED
    snapshots = devices.parent / "snapshots"
    assert (snapshots / "sw1").is_dir()
    assert not (snapshots / "sw2").exists()  # the wrong device: not written
    assert "sw2: the device's hostname is 'sw1.example.net', not 'sw2'" in caplog.text
    assert "failed at hostname" in caplog.text


def test_check_hostname_hints_at_the_settings_without_domains(
    devices: Path, collected: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    cli.main(["collect", str(devices / "sw1.yaml"), "--check-hostname"])
    assert "list it in netboxsync.yaml" in caplog.text


def test_without_the_option_names_arent_compared(devices: Path, collected: list[str]) -> None:
    cli.main(["collect", str(devices / "sw2.yaml")])
    assert (devices.parent / "snapshots" / "sw2").is_dir()


def test_ingest_checks_the_snapshot_it_uses(
    workdir: Path,
    fake_netbox: FakeNetBox,
    collected: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    code = cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run", "--check-hostname"])
    assert code == cli.EXIT_FAILED
    assert "failed at hostname" in caplog.text
    (workdir / "netboxsync.yaml").write_text("domains: [example.net]\n")
    code = cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run", "--check-hostname"])
    assert code == cli.EXIT_OK
