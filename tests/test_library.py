"""The device type library: download, cache, index by part number, local files."""

import json
from pathlib import Path

import pytest

from netboxsync.config import ConfigError
from netboxsync.library import (
    API_URL,
    RAW_URL,
    REPO,
    Library,
    LibraryError,
    TypeSource,
    load_local_types,
)

SHA = "a" * 40

NEXUS_YAML = """\
manufacturer: Cisco
model: Nexus 93180YC-EX
slug: cisco-nexus-93180yc-ex
part_number: N9K-C93180YC-EX
u_height: 1
is_full_depth: true
interfaces:
  - name: mgmt0
    type: 1000base-t
    mgmt_only: true
  - name: Ethernet1/1
    type: 25gbase-x-sfp28
"""

#: Named after something other than its part number, as 248 Cisco files are.
ROUTER_YAML = """\
manufacturer: Cisco
model: Cisco 1720
slug: cisco-1720
part_number: CISCO1720
u_height: 1
is_full_depth: false
"""


class FakeGitHub:
    """Serves one commit of the library; counts requests."""

    def __init__(self, files: dict[str, str], *, broken: str | None = None) -> None:
        self.files = files
        self.broken = broken
        self.requests: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.requests.append(url)
        if url == f"{API_URL}/repos/{REPO}/commits/master":
            return json.dumps({"sha": SHA}).encode()
        if url == f"{API_URL}/repos/{REPO}/git/trees/{SHA}:device-types/Cisco":
            tree = [{"path": name, "type": "blob"} for name in self.files]
            return json.dumps({"tree": [*tree, {"path": "README", "type": "blob"}]}).encode()
        prefix = f"{RAW_URL}/{REPO}/{SHA}/device-types/Cisco/"
        if url.startswith(prefix) and url.removeprefix(prefix) in self.files:
            if url.removeprefix(prefix) == self.broken:
                raise LibraryError(f"{url}: connection reset")
            return self.files[url.removeprefix(prefix)].encode()
        raise LibraryError(f"{url}: HTTP 404 Not Found")


FILES = {"N9K-C93180YC-EX.yaml": NEXUS_YAML, "1720.yaml": ROUTER_YAML}


def library(tmp_path: Path, github: FakeGitHub, ref: str | None = None) -> Library:
    return Library(ref, cache_dir=tmp_path / "cache", fetch=github, workers=2)


def test_branch_is_resolved_and_files_are_indexed_by_part_number(tmp_path: Path) -> None:
    source = TypeSource(library(tmp_path, FakeGitHub(FILES)))
    found = source.find("Cisco", "CISCO1720")
    assert found.model == "Cisco 1720"
    assert found.source == "library@aaaaaaa Cisco/1720.yaml"
    assert source.library.sha == SHA


def test_a_pinned_commit_is_downloaded_once(tmp_path: Path) -> None:
    github = FakeGitHub(FILES)
    library(tmp_path, github, SHA).definitions("Cisco")
    assert len(github.requests) == 3  # tree + two files; no commit lookup for a SHA
    again = FakeGitHub(FILES)
    assert len(library(tmp_path, again, SHA).definitions("Cisco")) == 2
    assert again.requests == []


def test_failed_download_leaves_nothing_cached(tmp_path: Path) -> None:
    with pytest.raises(LibraryError, match="connection reset"):
        library(tmp_path, FakeGitHub(FILES, broken="1720.yaml"), SHA).definitions("Cisco")
    github = FakeGitHub(FILES)
    assert len(library(tmp_path, github, SHA).definitions("Cisco")) == 2
    assert len(github.requests) == 3


def test_unknown_manufacturer(tmp_path: Path) -> None:
    with pytest.raises(LibraryError, match="no folder 'device-types/Juniper'"):
        library(tmp_path, FakeGitHub(FILES), SHA).definitions("Juniper")


def test_unknown_part_number_points_to_local_types(tmp_path: Path) -> None:
    source = TypeSource(library(tmp_path, FakeGitHub(FILES)))
    with pytest.raises(LibraryError) as exc:
        source.find("Cisco", "N9K-X")
    assert str(exc.value) == (
        "Cisco 'N9K-X' (as the device reports it) isn't in the device type library at "
        "aaaaaaa: no file has it as part_number, file name or model; add a file in the "
        "library's format to --local-types"
    )


#: Named and modelled after the FEX's PID, but filed under a shorter part number.
FEX_YAML = """\
manufacturer: Cisco
model: N2K-C2348TQ-10GE
slug: cisco-n2k-c2348tq-10ge
part_number: N2K-C2348TQ
u_height: 1
is_full_depth: true
"""


def test_falls_back_to_the_file_name(tmp_path: Path) -> None:
    files = {
        **FILES,
        "N2K-C2348TQ-10GE.yaml": FEX_YAML.replace("model: N2K-C2348TQ-10GE", "model: FEX"),
    }
    found = TypeSource(library(tmp_path, FakeGitHub(files), SHA)).find("Cisco", "N2K-C2348TQ-10GE")
    assert found.part_number == "N2K-C2348TQ-10GE"
    assert found.model == "FEX"
    assert found.note == (
        "found by file name: library@aaaaaaa Cisco/N2K-C2348TQ-10GE.yaml has part_number "
        "'N2K-C2348TQ'; imported with part_number 'N2K-C2348TQ-10GE', as the device reports it"
    )


def test_falls_back_to_the_model(tmp_path: Path) -> None:
    files = {**FILES, "fex.yaml": FEX_YAML}
    found = TypeSource(library(tmp_path, FakeGitHub(files), SHA)).find("Cisco", "N2K-C2348TQ-10GE")
    assert found.part_number == "N2K-C2348TQ-10GE"
    assert found.note is not None
    assert found.note.startswith("found by model:")


def test_part_number_wins_over_name_and_model(tmp_path: Path) -> None:
    files = {**FILES, "N2K-C2348TQ-10GE.yaml": FEX_YAML}
    found = TypeSource(library(tmp_path, FakeGitHub(files), SHA)).find("Cisco", "N2K-C2348TQ")
    assert found.note is None
    assert found.part_number == "N2K-C2348TQ"


def test_not_found_names_the_closest_files(tmp_path: Path) -> None:
    files = {**FILES, "x.yaml": FEX_YAML.replace("model: N2K-C2348TQ-10GE", "model: FEX")}
    with pytest.raises(LibraryError) as exc:
        TypeSource(library(tmp_path, FakeGitHub(files), SHA)).find("Cisco", "N2K-C2348TQ-10G")
    assert "(closest: library@aaaaaaa Cisco/x.yaml with part_number 'N2K-C2348TQ')" in str(
        exc.value
    )


def test_local_types_win(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    (local / "nexus.yaml").write_text(NEXUS_YAML.replace("Nexus 93180YC-EX", "Our Nexus"))
    github = FakeGitHub(FILES)
    source = TypeSource(library(tmp_path, github, SHA), load_local_types(local))
    found = source.find("Cisco", "N9K-C93180YC-EX")
    assert found.model == "Our Nexus"
    assert found.source == str(local / "nexus.yaml")
    assert github.requests == []  # the library wasn't needed


def test_a_local_file_named_by_the_pid_is_found(tmp_path: Path) -> None:
    # Cisco/WS-C3750-24TS-S.yaml whose part_number field says something else.
    local = tmp_path / "local" / "Cisco"
    local.mkdir(parents=True)
    text = NEXUS_YAML.replace("N9K-C93180YC-EX", "WS-C3750-24TS")
    (local / "WS-C3750-24TS-S.yaml").write_text(text)
    source = TypeSource(library(tmp_path, FakeGitHub(FILES), SHA), load_local_types(local))
    found = source.find("Cisco", "WS-C3750-24TS-S")
    assert found.source == str(local / "WS-C3750-24TS-S.yaml")
    assert found.part_number == "WS-C3750-24TS-S"  # as the device reports it
    assert found.note is not None
    assert "found by file name" in found.note


def test_a_local_file_of_another_manufacturer_is_pointed_out(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    text = NEXUS_YAML.replace("N9K-C93180YC-EX", "WS-C3750-24TS-S").replace(
        "manufacturer: Cisco", "manufacturer: cisco"
    )
    (local / "WS-C3750-24TS-S.yaml").write_text(text)
    source = TypeSource(library(tmp_path, FakeGitHub(FILES), SHA), load_local_types(local))
    with pytest.raises(LibraryError, match="its manufacturer is 'cisco', not 'Cisco'"):
        source.find("Cisco", "WS-C3750-24TS-S")


def test_part_number_in_two_files_is_an_error(tmp_path: Path) -> None:
    files = {**FILES, "copy.yaml": ROUTER_YAML}
    with pytest.raises(LibraryError, match="several files"):
        TypeSource(library(tmp_path, FakeGitHub(files), SHA)).find("Cisco", "CISCO1720")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (NEXUS_YAML.replace("part_number: N9K-C93180YC-EX\n", ""), "missing part_number"),
        ("- a list\n", "expected a mapping"),
        ("model: [\n", "not valid YAML"),
    ],
)
def test_invalid_local_types(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / "bad.yaml").write_text(text)
    with pytest.raises(ConfigError, match=message):
        load_local_types(tmp_path)


def test_local_types_must_be_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not a directory"):
        load_local_types(tmp_path / "missing")
