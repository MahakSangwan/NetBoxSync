"""Device type definitions: the community devicetype-library, plus local files (D29).

The library (github.com/netbox-community/devicetype-library) is downloaded on
the fly at a pinned commit, or at the head of master when none is given. Only
the manufacturer folders that are needed are downloaded, and each one is cached
by commit, so a pinned commit is downloaded once.

Files are indexed by their `part_number` field, never by file name: about a
quarter of the Cisco files are named something else ("1720.yaml" holds
CISCO1720). The part number is what a device reports as its model.

Local files (`--local-types`) use the library's format and take precedence,
for models the library lacks or gets wrong.
"""

import json
import logging
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from netboxsync.config import ConfigError

log = logging.getLogger(__name__)

REPO = "netbox-community/devicetype-library"
DEFAULT_REF = "master"
API_URL = "https://api.github.com"
RAW_URL = "https://raw.githubusercontent.com"
#: Optional: GitHub allows 60 API calls an hour without one; we make two per run.
GITHUB_TOKEN_ENV = "GITHUB_TOKEN"
#: Marks a manufacturer folder in the cache as completely downloaded.
_COMPLETE = ".complete"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_YAML = (".yaml", ".yml")

#: Safe either way; the C one reads the ~1000 Cisco files in under a second.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

#: url -> body. Raises LibraryError on any failure.
Fetch = Callable[[str], bytes]


class LibraryError(Exception):
    """The library can't be downloaded, or doesn't have what was asked for."""


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "netboxsync" / "devicetype-library"


def http_fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "netboxsync"})
    token = os.environ.get(GITHUB_TOKEN_ENV)
    if token and url.startswith(API_URL):
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body: bytes = response.read()
            return body
    except urllib.error.HTTPError as exc:
        hint = ""
        if exc.code == 403 and url.startswith(API_URL):
            hint = f" (rate limited? set {GITHUB_TOKEN_ENV})"
        raise LibraryError(f"{url}: HTTP {exc.code} {exc.reason}{hint}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LibraryError(f"{url}: {getattr(exc, 'reason', exc)}") from exc


@dataclass(frozen=True)
class TypeDefinition:
    """One device type file, in the library's format."""

    #: Where it came from, for messages: "library@1a2b3c4 Cisco/1720.yaml" or a path.
    source: str
    data: dict[str, Any]

    @property
    def manufacturer(self) -> str:
        return str(self.data["manufacturer"])

    @property
    def part_number(self) -> str | None:
        pn = self.data.get("part_number")
        return str(pn) if pn else None

    @property
    def model(self) -> str:
        return str(self.data["model"])


class Library:
    """The library at one commit."""

    def __init__(
        self,
        ref: str | None = None,
        *,
        cache_dir: Path | None = None,
        fetch: Fetch = http_fetch,
        workers: int = 16,
    ) -> None:
        self.ref = ref or DEFAULT_REF
        self._cache_dir = cache_dir or default_cache_dir()
        self._fetch = fetch
        self._workers = workers
        self._sha: str | None = None
        self._loaded: dict[str, list[TypeDefinition]] = {}

    @property
    def sha(self) -> str:
        """The commit `ref` names; a branch is resolved once per run."""
        if self._sha is None:
            if _SHA.match(self.ref):
                self._sha = self.ref
            else:
                url = f"{API_URL}/repos/{REPO}/commits/{urllib.parse.quote(self.ref)}"
                self._sha = str(_json(self._fetch(url), url)["sha"])
                log.info("device type library: %s is commit %s", self.ref, self._sha)
        return self._sha

    def definitions(self, manufacturer: str) -> list[TypeDefinition]:
        """Every device type of one manufacturer (its folder under device-types/)."""
        if manufacturer not in self._loaded:
            folder = self._cache_dir / self.sha / manufacturer
            if not (folder / _COMPLETE).is_file():
                self._download(manufacturer, folder)
            else:
                log.debug("device type library: %s from cache %s", manufacturer, folder)
            self._loaded[manufacturer] = [
                d
                for path in sorted(folder.iterdir())
                if path.suffix in _YAML
                and (d := self._parse(path, f"library@{self.sha[:7]} {manufacturer}/{path.name}"))
            ]
        return self._loaded[manufacturer]

    def _download(self, manufacturer: str, folder: Path) -> None:
        path = f"device-types/{manufacturer}"
        url = f"{API_URL}/repos/{REPO}/git/trees/{self.sha}:{urllib.parse.quote(path)}"
        try:
            tree = _json(self._fetch(url), url)
        except LibraryError as exc:
            if "HTTP 404" in str(exc):
                raise LibraryError(
                    f"the device type library has no folder {path!r} at {self.sha[:7]}"
                ) from exc
            raise
        if tree.get("truncated"):
            raise LibraryError(f"{url}: GitHub truncated the listing")
        names = [
            e["path"]
            for e in tree.get("tree", [])
            if e.get("type") == "blob" and e["path"].endswith(_YAML)
        ]
        log.info(
            "device type library: downloading %d %s files at %s",
            len(names),
            manufacturer,
            self.sha[:7],
        )

        def get(name: str) -> tuple[str, bytes]:
            raw = f"{RAW_URL}/{REPO}/{self.sha}/{urllib.parse.quote(f'{path}/{name}')}"
            return name, self._fetch(raw)

        with ThreadPoolExecutor(self._workers) as pool:
            files = list(pool.map(get, names))
        # Written aside and moved into place, so a failed download leaves no
        # half-filled folder behind that looks complete.
        partial = folder.with_name(folder.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        for name, body in files:
            (partial / name).write_bytes(body)
        (partial / _COMPLETE).touch()
        shutil.rmtree(folder, ignore_errors=True)
        partial.rename(folder)

    @staticmethod
    def _parse(path: Path, source: str) -> TypeDefinition | None:
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=_LOADER)
        except (OSError, yaml.YAMLError) as exc:
            log.warning("device type library: skipping %s: %s", source, exc)
            return None
        if not isinstance(data, dict) or not data.get("manufacturer") or not data.get("model"):
            log.warning("device type library: skipping %s: not a device type", source)
            return None
        return TypeDefinition(source, data)


def _json(body: bytes, url: str) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise LibraryError(f"{url}: not JSON") from exc
    if not isinstance(data, dict):
        raise LibraryError(f"{url}: unexpected response")
    return data


#: What a local file must have: the library's required keys, plus the part
#: number, since that's how it's found.
LOCAL_REQUIRED = ("manufacturer", "model", "slug", "part_number")


def load_local_types(directory: Path) -> list[TypeDefinition]:
    """Every *.yaml / *.yml under `directory`, in the library's format."""
    if not directory.is_dir():
        raise ConfigError(f"{directory}: not a directory")
    found = []
    for path in sorted(p for p in directory.rglob("*") if p.suffix in _YAML and p.is_file()):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ConfigError(f"{path}: {exc.strerror or exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path}: not valid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: not a device type (expected a mapping)")
        missing = [k for k in LOCAL_REQUIRED if not data.get(k)]
        if missing:
            raise ConfigError(f"{path}: missing {', '.join(missing)}")
        found.append(TypeDefinition(str(path), data))
    return found


class TypeSource:
    """Finds a definition by manufacturer and part number: local files first."""

    def __init__(self, library: Library, local: Iterable[TypeDefinition] = ()) -> None:
        self.library = library
        self.local = list(local)

    def find(self, manufacturer: str, part_number: str) -> TypeDefinition:
        def one(pool: list[TypeDefinition]) -> TypeDefinition | None:
            matches = [
                d for d in pool if d.manufacturer == manufacturer and d.part_number == part_number
            ]
            if len(matches) > 1:
                raise LibraryError(
                    f"part number {part_number!r} is in several files: "
                    + ", ".join(d.source for d in matches)
                )
            return matches[0] if matches else None

        found = one(self.local) or one(self.library.definitions(manufacturer))
        if found is not None:
            return found
        raise LibraryError(
            f"{manufacturer} part number {part_number!r} isn't in the device type library "
            f"at {self.library.sha[:7]}"
            + (" or the local types" if self.local else "")
            + "; add a file in the library's format to --local-types"
        )
