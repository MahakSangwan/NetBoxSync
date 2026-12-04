"""Device type definitions: the community devicetype-library, plus local files (D29).

The library (github.com/netbox-community/devicetype-library) is downloaded on
the fly at a pinned commit, or at the head of master when none is given. Only
the manufacturer folders that are needed are downloaded, and each one is cached
by commit, so a pinned commit is downloaded once.

A type is found by the PID the device reports, matched against each file's
`part_number` field: about a quarter of the Cisco files are named something
else ("1720.yaml" holds CISCO1720). When no part number matches, a library
file whose name or `model` is exactly the PID is used instead, with its part
number set to the PID (and a warning): the library isn't consistent, e.g.
N2K-C2348TQ-10GE.yaml has part_number N2K-C2348TQ while the FEX reports
N2K-C2348TQ-10GE. NetBox then holds the PID the device reports, so the
part-number lookup in `check` and `ingest` stays exact.

Local files (`--local-types`, default ./device-types) use the library's
format and take precedence, for models the library lacks or gets wrong; they
are found the same ways, by part number, then file name, then model.
"""

import difflib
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
    #: The file name without its extension.
    stem: str = ""
    #: Set when the file was found by name or model, not part number: what changed.
    note: str | None = None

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
        return TypeDefinition(source, data, path.stem)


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
        found.append(TypeDefinition(str(path), data, path.stem))
    return found


class TypeSource:
    """Finds a definition by manufacturer and part number: local files first."""

    def __init__(self, library: Library, local: Iterable[TypeDefinition] = ()) -> None:
        self.library = library
        self.local = list(local)

    def find(self, manufacturer: str, part_number: str) -> TypeDefinition:
        """The file for the PID a device reports (see the module docstring for the order)."""

        def one(pool: list[TypeDefinition], matches_: Any, by: str) -> TypeDefinition | None:
            matches = [d for d in pool if d.manufacturer == manufacturer and matches_(d)]
            if len(matches) > 1:
                raise LibraryError(
                    f"{manufacturer} {part_number!r} matches several files by {by}: "
                    + ", ".join(d.source for d in matches)
                )
            return matches[0] if matches else None

        # Part number first, local files before the library's; then a file
        # name or model that is the PID, local files first again.
        found = one(self.local, lambda d: d.part_number == part_number, "part number")
        if found is not None:
            return found
        library = self.library.definitions(manufacturer)
        found = one(library, lambda d: d.part_number == part_number, "part number")
        if found is not None:
            return found
        for pool, by, matches_ in (
            (self.local, "file name", lambda d: d.stem == part_number),
            (self.local, "model", lambda d: d.model == part_number),
            (library, "file name", lambda d: d.stem == part_number),
            (library, "model", lambda d: d.model == part_number),
        ):
            found = one(pool, matches_, by)
            if found is not None:
                return TypeDefinition(
                    found.source,
                    {**found.data, "part_number": part_number},
                    found.stem,
                    note=(
                        f"found by {by}: {found.source} has part_number "
                        f"{found.part_number!r}; imported with part_number {part_number!r}, "
                        "as the device reports it"
                    ),
                )
        raise LibraryError(self._not_found(manufacturer, part_number, library))

    def _not_found(self, manufacturer: str, part_number: str, library: list[TypeDefinition]) -> str:
        where = f"the device type library at {self.library.sha[:7]}"
        if self.local:
            where += " or the local types"
        message = (
            f"{manufacturer} {part_number!r} (as the device reports it) isn't in {where}: "
            "no file has it as part_number, file name or model"
        )
        others = [d for d in self.local if d.manufacturer != manufacturer]
        if any(part_number in (d.part_number, d.stem, d.model) for d in others):
            wrong = next(d for d in others if part_number in (d.part_number, d.stem, d.model))
            message += (
                f" ({wrong.source} has it, but its manufacturer is {wrong.manufacturer!r}, "
                f"not {manufacturer!r})"
            )
        candidates = {d.part_number: d for d in [*self.local, *library] if d.part_number}
        close = difflib.get_close_matches(part_number, list(candidates), n=3, cutoff=0.8)
        if close:
            message += (
                " (closest: "
                + ", ".join(f"{candidates[pn].source} with part_number {pn!r}" for pn in close)
                + ")"
            )
        return message + "; add a file in the library's format to --local-types"
