import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from netboxlabs.diode.sdk.ingester import Entity, Site, Tag

from netboxsync import cli, ingest, netbox
from netboxsync.diode import TAG, DryRunIngester, IngestError, send, warn_if_tls_verify_skipped
from netboxsync.library import Library
from netboxsync.netbox import InterfaceRecord, IPAddressRecord, MACAddressRecord, VRFRecord
from netboxsync.snapshot import write_snapshot
from tests.test_devices import record
from tests.test_library import FILES, FakeGitHub
from tests.test_netbox_check import NETBOX, FakeNetBox
from tests.test_snapshot import make_snapshot

DEVICE_YAML = """\
driver: cisco-nxos
host: psm.example.net
username: "netops@10.0.0.5@psm.example.net"
key_file: ~/.ssh/id_ed25519
site: NYC-DC01
role: core-switch
"""


def site_entity() -> Any:
    return Entity(site=Site(name="NYC-DC01", tags=[Tag(name=TAG)]))


class RecordingIngester:
    def __init__(self, errors: list[str] | None = None) -> None:
        self.calls: list[tuple[list[Any], dict[str, Any] | None]] = []
        self.errors = errors or []

    def ingest(self, entities: Any, *, metadata: dict[str, Any] | None = None) -> Any:
        self.calls.append((list(entities), metadata))
        return SimpleNamespace(errors=self.errors)

    def close(self) -> None:
        pass


def test_send_attaches_run_metadata() -> None:
    rec = RecordingIngester()
    sent = send(rec, [site_entity()], run_id="r1", device_label="sw1", snapshot=Path("s/x.json"))
    assert sent == 1
    entities, metadata = rec.calls[0]
    assert len(entities) == 1
    assert metadata == {
        "run_id": "r1",
        "device_label": "sw1",
        "snapshot": "x.json",
        "netboxsync_version": "0.1.0",
    }


def test_send_nothing_makes_no_request() -> None:
    rec = RecordingIngester()
    assert send(rec, [], run_id="r1", device_label="sw1", snapshot=Path("x.json")) == 0
    assert rec.calls == []


def test_diode_errors_raise() -> None:
    rec = RecordingIngester(errors=["bad site"])
    with pytest.raises(IngestError, match=r"run r1.*bad site"):
        send(rec, [site_entity()], run_id="r1", device_label="sw1", snapshot=Path("x.json"))


def test_dry_run_writes_the_request(tmp_path: Path) -> None:
    send(
        DryRunIngester(tmp_path),
        [site_entity()],
        run_id="r1",
        device_label="sw1",
        snapshot=Path("x.json"),
    )
    (out,) = tmp_path.glob("*.json")
    request = json.loads(out.read_text())
    assert request["entities"][0]["site"]["name"] == "NYC-DC01"
    assert request["entities"][0]["site"]["tags"] == [{"name": "netboxsync"}]
    assert request["metadata"]["run_id"] == "r1"


def dry_run_entities(workdir: Path) -> list[dict[str, Any]]:
    """Every entity in the dry-run output, in the order the files were written."""
    return [
        entity
        for path in sorted((workdir / "dryrun").glob("*.json"))
        for entity in json.loads(path.read_text())["entities"]
    ]


def only_slice(entities: list[Any]) -> list[Any]:
    def no_check(*args: Any) -> None:
        pass

    def verified(*args: Any) -> list[str]:
        return []

    return [ingest.Slice("test", lambda inp: entities, no_check, verified)]


@pytest.fixture(autouse=True)
def fake_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """ingest imports device types (D36): never from the real GitHub in tests."""
    github = FakeGitHub(FILES)
    monkeypatch.setattr(
        cli,
        "Library",
        lambda ref, cache_dir: Library(ref, cache_dir=tmp_path / "cache", fetch=github),
    )
    return github


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sw1.yaml").write_text(DEVICE_YAML)
    write_snapshot(make_snapshot(), tmp_path / "snapshots")
    return tmp_path


def test_ingest_dry_run_without_netbox(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "SLICES", only_slice([site_entity()]))
    assert (
        cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run", "--no-check"]) == cli.EXIT_OK
    )
    assert len(list((workdir / "dryrun").glob("*.json"))) == 1


def test_no_check_needs_dry_run(workdir: Path) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--no-check"]) == cli.EXIT_INPUT


def test_ingest_runs_the_check_first(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (workdir / "sw1.yaml").write_text(DEVICE_YAML.replace("NYC-DC01", "NYC-DC1"))
    monkeypatch.setattr(netbox.PynetboxReader, "from_env", classmethod(lambda cls: NETBOX))
    monkeypatch.setattr(ingest, "SLICES", only_slice([site_entity()]))
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_FAILED
    assert not (workdir / "dryrun").exists()


def test_snapshot_of_another_device_is_refused(workdir: Path) -> None:
    (workdir / "sw2.yaml").write_text(DEVICE_YAML)
    snap = next((workdir / "snapshots" / "sw1").glob("*.json"))
    code = cli.main(
        ["ingest", "sw2.yaml", "--no-collect", "--snapshot", str(snap), "--dry-run", "--no-check"]
    )
    assert code == cli.EXIT_FAILED


def test_bad_device_file_is_an_input_error(workdir: Path) -> None:
    (workdir / "bad.yaml").write_text("driver: cisco-ios\n")
    assert cli.main(["check", "bad.yaml"]) == cli.EXIT_INPUT


def test_check_without_netbox_env(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NETBOX_URL", raising=False)
    assert cli.main(["check", "sw1.yaml"]) == cli.EXIT_FAILED


# -- slice 1 through the CLI ---------------------------------------------------


@pytest.fixture
def fake_netbox(monkeypatch: pytest.MonkeyPatch) -> FakeNetBox:
    reader = FakeNetBox(NETBOX.objects)
    monkeypatch.setattr(netbox.PynetboxReader, "from_env", classmethod(lambda cls: reader))
    return reader


def test_dry_run_sends_the_device(workdir: Path, fake_netbox: FakeNetBox) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_OK
    device = dry_run_entities(workdir)[0]["device"]
    assert device["name"] == "sw1.example.net"
    assert device["custom_fields"] == {"chassis_serial": {"text": "FDO12345678"}}


def test_dry_run_refers_to_the_netbox_type(workdir: Path, fake_netbox: FakeNetBox) -> None:
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_OK
    device_type = dry_run_entities(workdir)[0]["device"]["device_type"]
    assert device_type["model"] == "Nexus 93180YC-EX"
    assert device_type["part_number"] == "N9K-C93180YC-EX"


def test_ingest_refuses_a_type_netbox_lacks(
    workdir: Path, fake_netbox: FakeNetBox, caplog: pytest.LogCaptureFixture
) -> None:
    fake_netbox.type_list = []
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_FAILED
    assert "import-types" in caplog.text
    assert not (workdir / "dryrun").exists()


def test_check_runs_device_checks_with_a_snapshot(
    workdir: Path, fake_netbox: FakeNetBox, caplog: pytest.LogCaptureFixture
) -> None:
    fake_netbox.custom_fields = []
    assert cli.main(["check", "sw1.yaml"]) == cli.EXIT_FAILED
    assert "chassis_serial" in caplog.text


def test_check_without_a_snapshot_checks_the_file_only(
    workdir: Path, fake_netbox: FakeNetBox, caplog: pytest.LogCaptureFixture
) -> None:
    fake_netbox.custom_fields = []  # would fail the device checks
    code = cli.main(["check", "sw1.yaml", "--snapshot-dir", str(workdir / "none")])
    assert code == cli.EXIT_OK
    assert "checking the device file only" in caplog.text


def test_ingest_reads_the_device_back(
    workdir: Path, fake_netbox: FakeNetBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Applying(fake_netbox)
    monkeypatch.setattr(cli, "connect", lambda: rec)
    assert cli.main(["ingest", "sw1.yaml", "--no-collect"]) == cli.EXIT_OK
    # device, interfaces, MACs, primary MACs, VRFs, addresses, primary IP: in order
    assert [len(entities) for entities, _ in rec.calls] == [1, 3, 1, 1, 1, 2, 1]


class Applying(RecordingIngester):
    """A Diode that applies each request to the fake NetBox straight away."""

    def __init__(self, netbox_: FakeNetBox) -> None:
        super().__init__()
        self.netbox = netbox_

    def ingest(self, entities: Any, *, metadata: dict[str, Any] | None = None) -> Any:
        for entity in entities:
            if entity.HasField("device"):
                self.netbox.device_list = [record()]
            if entity.HasField("mac_address"):
                m = entity.mac_address
                macs = self.netbox.mac_list.setdefault(100, [])
                macs.append(
                    MACAddressRecord(len(macs) + 1, m.mac_address, m.assigned_object_interface.name)
                )
            if entity.HasField("interface") and entity.interface.HasField("primary_mac_address"):
                i = entity.interface
                self.netbox.interface_list[100] = [
                    replace(r, primary_mac=i.primary_mac_address.mac_address)
                    if r.name == i.name
                    else r
                    for r in self.netbox.interface_list[100]
                ]
            elif entity.HasField("interface"):
                i = entity.interface
                self.netbox.interface_list.setdefault(100, []).append(
                    InterfaceRecord(
                        id=len(self.netbox.interface_list.get(100, [])) + 1,
                        name=i.name,
                        type=i.type or None,
                        enabled=i.enabled,
                        mtu=i.mtu if i.HasField("mtu") else None,
                        description=i.description,
                        parent=i.parent.name if i.HasField("parent") else None,
                        lag=i.lag.name or None if i.HasField("lag") else None,
                    )
                )
            if entity.HasField("vrf"):
                v = entity.vrf
                self.netbox.vrf_list.append(
                    VRFRecord(len(self.netbox.vrf_list) + 1, v.name, v.enforce_unique)
                )
            if entity.HasField("ip_address"):
                a = entity.ip_address
                self.netbox.ip_list.append(
                    IPAddressRecord(
                        id=len(self.netbox.ip_list) + 1,
                        address=a.address,
                        vrf=a.vrf.name or None,
                        role=a.role or None,
                        device_id=100,
                        device="sw1.example.net",
                        interface=a.assigned_object_interface.name,
                    )
                )
            if entity.HasField("device") and entity.device.HasField("primary_ip4"):
                self.netbox.device_list = [record(primary_ip4=entity.device.primary_ip4.address)]
        return super().ingest(entities, metadata=metadata)


def test_ingest_stops_when_a_slice_does_not_read_back(
    workdir: Path,
    fake_netbox: FakeNetBox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rec = RecordingIngester()  # accepts, but nothing is ever applied
    fake_netbox.device_list = [record()]  # the device is there, interfaces never arrive
    monkeypatch.setattr(cli, "connect", lambda: rec)
    assert (
        cli.main(["ingest", "sw1.yaml", "--no-collect", "--verify-timeout", "0"]) == cli.EXIT_FAILED
    )
    assert "interface 'mgmt0' is missing" in caplog.text
    assert "interfaces: NetBox doesn't match" in caplog.text


def test_ingest_fails_when_netbox_differs(
    workdir: Path,
    fake_netbox: FakeNetBox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(cli, "connect", lambda: RecordingIngester())
    fake_netbox.device_list = [record(role="access-switch")]
    code = cli.main(["ingest", "sw1.yaml", "--no-collect", "--verify-timeout", "0"])
    assert code == cli.EXIT_FAILED
    assert "role is 'access-switch', expected 'core-switch'" in caplog.text


def test_skip_tls_verify_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DIODE_SKIP_TLS_VERIFY", "True")
    warn_if_tls_verify_skipped()
    assert "don't check certificates" in caplog.text
    caplog.clear()
    monkeypatch.setenv("DIODE_SKIP_TLS_VERIFY", "false")
    warn_if_tls_verify_skipped()
    assert caplog.text == ""


def test_a_write_slice_goes_through_the_netbox_api(
    workdir: Path,
    fake_netbox: FakeNetBox,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shared addresses (D33): written, read back, never sent to Diode."""
    caplog.set_level("INFO")
    calls: list[str] = []

    def write(inp: Any, reader: Any, writer: Any) -> list[str]:
        calls.append("dry run" if writer is None else "write")
        return ["shared address 10.1.0.1/24 (global) on Vlan10 created (#1)"]

    def no_check(*args: Any) -> None:
        pass

    def verified(*args: Any) -> list[str]:
        calls.append("verify")
        return []

    monkeypatch.setattr(
        ingest, "SLICES", [ingest.Slice("shared", lambda inp: [], no_check, verified, write)]
    )
    rec = RecordingIngester()
    monkeypatch.setattr(cli, "connect", lambda: rec)
    assert cli.main(["ingest", "sw1.yaml", "--no-collect"]) == cli.EXIT_OK
    assert calls == ["write", "verify"]
    assert rec.calls == []
    assert "shared written through the NetBox API" in caplog.text

    calls.clear()
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_OK
    assert calls == ["dry run"]
    assert "dry run: shared address 10.1.0.1/24" in caplog.text
