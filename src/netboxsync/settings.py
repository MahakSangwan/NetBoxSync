"""Run-wide settings, from `./netboxsync.yaml` when it's there (D42).

```yaml
domains:          # stripped from neighbour names (D41)
  - company.com
```

Unknown keys are errors, as in device files (D3). No file: the defaults.
"""

import logging
import re
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, ValidationError

from netboxsync.config import ConfigError, _read_yaml, _Strict, _validation_message

log = logging.getLogger(__name__)

SETTINGS_FILE = "netboxsync.yaml"
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*$")


def _domain(value: str) -> str:
    domain = value.strip().strip(".").lower()
    if not _DOMAIN.match(domain):
        raise ValueError(f"not a domain name: {value!r}")
    return domain


class Settings(_Strict):
    #: Domains a hostname may end with, e.g. "company.com" (D42).
    domains: tuple[Annotated[str, AfterValidator(_domain)], ...] = ()


def load_settings(path: Path | None = None) -> Settings:
    """The settings file, or the defaults when there is none."""
    path = path or Path(SETTINGS_FILE)
    if not path.is_file():
        return Settings()
    log.info("using settings in %s", path)
    data = _read_yaml(path) or {}
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_validation_message(path, exc)) from exc


def strip_domain(name: str, domains: tuple[str, ...]) -> str:
    """The name without the longest of `domains` it ends with (after a dot)."""
    lower = name.lower()
    for domain in sorted(domains, key=len, reverse=True):
        if lower.endswith("." + domain) and len(name) > len(domain) + 1:
            return name[: -len(domain) - 1]
    return name
