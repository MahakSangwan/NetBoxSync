"""The settings file, ./netboxsync.yaml (D42)."""

from pathlib import Path

import pytest

from netboxsync import cli
from netboxsync.config import ConfigError
from netboxsync.settings import Settings, load_settings, strip_domain
from tests.test_diode_and_cli import fake_library, fake_netbox, workdir  # noqa: F401

pytestmark = pytest.mark.usefixtures("fake_library")


def test_no_file_gives_the_defaults(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "netboxsync.yaml") == Settings()


def test_domains_are_cleaned_up(tmp_path: Path) -> None:
    path = tmp_path / "netboxsync.yaml"
    path.write_text("domains:\n  - Company.COM\n  - .corp.company.com.\n")
    assert load_settings(path).domains == ("company.com", "corp.company.com")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("domain: company.com\n", "domain"),  # a typo'd key
        ("domains:\n  - company com\n", "not a domain name"),
    ],
)
def test_bad_settings_are_errors(tmp_path: Path, text: str, error: str) -> None:
    path = tmp_path / "netboxsync.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=error):
        load_settings(path)


def test_the_longest_listed_domain_is_stripped() -> None:
    domains = ("company.com", "corp.company.com")
    assert strip_domain("SW-1.1-NEW.corp.company.com", domains) == "SW-1.1-NEW"
    assert strip_domain("SW-1.1-NEW.company.com", domains) == "SW-1.1-NEW"
    assert strip_domain("SW-1.1-NEW.other.net", domains) == "SW-1.1-NEW.other.net"
    assert strip_domain("company.com", domains) == "company.com"


def test_check_and_ingest_read_the_file_from_the_current_directory(
    workdir: Path,  # noqa: F811
    fake_netbox: object,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    caplog.set_level(logging.INFO)
    (workdir / "netboxsync.yaml").write_text("domains: [company.com]\n")
    cli.main(["check", "sw1.yaml"])
    assert "using settings in netboxsync.yaml" in caplog.text
    (workdir / "netboxsync.yaml").write_text("domain: [company.com]\n")
    assert cli.main(["ingest", "sw1.yaml", "--no-collect", "--dry-run"]) == cli.EXIT_INPUT
