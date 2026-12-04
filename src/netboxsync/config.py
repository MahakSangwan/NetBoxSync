"""Input files: one YAML file per device.

Everything a device can't tell us about itself (where it is, what role it
plays, how to reach it) is written down here by hand (D3). Unknown keys are
errors, so a misspelt key never silently drops a value.
"""

import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from netsdk.core import Credentials
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

#: Environment variable holding the SSH key passphrase, if the key has one.
KEY_PASSPHRASE_ENV = "NETBOXSYNC_KEY_PASSPHRASE"

Name = Annotated[str, Field(min_length=1)]


class ConfigError(Exception):
    """An input file is missing, unreadable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class StackPlacement(_Strict):
    """Where a stack member sits, if not where the device file's rack says (D44)."""

    rack: Name | None = None
    position: float | None = Field(default=None, gt=0)
    face: Literal["front", "rear"] | None = None


class DeviceStatus(StrEnum):
    """NetBox device statuses (dcim DeviceStatusChoices)."""

    OFFLINE = "offline"
    ACTIVE = "active"
    PLANNED = "planned"
    STAGED = "staged"
    FAILED = "failed"
    INVENTORY = "inventory"
    DECOMMISSIONING = "decommissioning"


class Creatable(StrEnum):
    """Reference objects a device file may allow the run to create (D4)."""

    REGION = "region"
    SITE = "site"
    LOCATION = "location"
    RACK = "rack"
    ROLE = "role"


class DeviceFile(_Strict):
    """One device to onboard."""

    #: netsdk driver; chosen by hand, never autodetected.
    driver: Literal["cisco-ios", "cisco-nxos"]
    #: SSH host: the CyberArk PSM jumphost, not the device (D5).
    host: Name
    port: int = Field(default=22, ge=1, le=65535)
    #: PSM username, which carries the target device.
    username: Name
    key_file: Path

    site: Name
    #: Only checked against the site's region, or used when creating the site.
    region: Name | None = None
    location: Name | None = None
    rack: Name | None = None
    #: Lowest rack unit the device occupies.
    position: float | None = Field(default=None, gt=0)
    face: Literal["front", "rear"] | None = None
    #: NetBox requires one; required here so Diode never fills in a placeholder.
    role: Name
    status: DeviceStatus = DeviceStatus.ACTIVE
    #: Interface holding the management (primary) IP, when it isn't mgmt0 (D6).
    management_interface: Name | None = None

    #: Reference objects this run may create when NetBox doesn't have them.
    create: frozenset[Creatable] = frozenset()
    #: A stack's other members' placement, by switch number (D44).
    stack: dict[Annotated[int, Field(ge=1)], StackPlacement] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_placement(self) -> Self:
        if self.position is not None and (self.rack is None or self.face is None):
            raise ValueError("position needs both rack and face")
        if self.face is not None and self.position is None:
            raise ValueError("face needs position")
        if self.position is not None and (self.position * 2) % 1:
            raise ValueError("position must be a multiple of 0.5")
        for number, member in self.stack.items():
            rack, position, face = self.placement(number)
            if member.face is not None and member.position is None:
                raise ValueError(f"stack switch {number}: face needs position")
            if position is not None and (rack is None or face is None):
                raise ValueError(
                    f"stack switch {number}: position needs a rack and a face, its own or "
                    "the device's"
                )
            if position is not None and (position * 2) % 1:
                raise ValueError(f"stack switch {number}: position must be a multiple of 0.5")
        return self

    def placement(self, number: int) -> tuple[str | None, float | None, str | None]:
        """A stack member's rack, position and face (D44): its own; with only a
        position, the device's rack and face. A member not listed isn't placed."""
        member = self.stack.get(number)
        if member is None:
            return None, None, None
        if member.rack is None and member.position is not None:
            return self.rack, member.position, member.face or self.face
        return (
            member.rack,
            member.position,
            member.face or (self.face if member.position is not None else None),
        )

    def credentials(self) -> Credentials:
        """SSH credentials; the key passphrase comes from the environment only."""
        passphrase = os.environ.get(KEY_PASSPHRASE_ENV)
        return Credentials(
            username=self.username,
            key_file=self.key_file.expanduser(),
            key_passphrase=SecretStr(passphrase) if passphrase else None,
        )


def _read_yaml(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path}: {exc.strerror or exc}") from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: not valid YAML: {exc}") from exc


def _validation_message(path: Path, exc: ValidationError) -> str:
    lines = [f"{path}: invalid"]
    for err in exc.errors():
        where = ".".join(str(p) for p in err["loc"]) or "(file)"
        lines.append(f"  {where}: {err['msg']}")
    return "\n".join(lines)


def load_device_file(path: Path) -> DeviceFile:
    data = _read_yaml(path)
    try:
        return DeviceFile.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_validation_message(path, exc)) from exc
