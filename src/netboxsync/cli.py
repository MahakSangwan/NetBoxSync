"""Command line: ping, check, collect, import-types, ingest.

`ingest` onboards one or more devices end to end (D36): collect, import
device types, then check and ingest each device in turn.

Exit status: 0 success, 1 the run failed (for any device), 2 bad input
(files or arguments).
"""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from netboxsync import __version__, cables, ingest
from netboxsync.collect import CollectError, collect, collect_transient, open_device
from netboxsync.config import ConfigError, DeviceFile, load_device_file
from netboxsync.device_types import import_types
from netboxsync.diode import DryRunIngester, IngestError, connect, new_run_id, send
from netboxsync.drivers import DRIVERS
from netboxsync.ingest import check_snapshot, resolve
from netboxsync.inputs import IngestInput, model_of, short_model, stack_members
from netboxsync.library import Library, LibraryError, TypeSource, load_local_types
from netboxsync.netbox import (
    CheckReport,
    NetBoxError,
    NetBoxReader,
    PynetboxReader,
    check_device_file,
)
from netboxsync.netbox_write import PynetboxWriter
from netboxsync.retry import retry
from netboxsync.settings import load_settings, strip_domain
from netboxsync.snapshot import (
    GetterStatus,
    Snapshot,
    SnapshotError,
    latest_snapshot_path,
    read_snapshot,
    write_snapshot,
)

log = logging.getLogger("netboxsync")

EXIT_OK, EXIT_FAILED, EXIT_INPUT = 0, 1, 2

#: Read-back differences logged per slice before the rest are counted.
MAX_PROBLEMS = 20
#: Local device types used by default when this directory exists (D36).
LOCAL_TYPES_DIR = "device-types"

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
YELLOW, RED, RESET = "\033[33m", "\033[31m", "\033[0m"


class ColourFormatter(logging.Formatter):
    """Warnings yellow, errors red (D36)."""

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        if record.levelno >= logging.ERROR:
            return f"{RED}{line}{RESET}"
        if record.levelno >= logging.WARNING:
            return f"{YELLOW}{line}{RESET}"
        return line


def use_colour(stream: TextIO) -> bool:
    """Only on a terminal, and never with NO_COLOR set (no-color.org)."""
    return not os.environ.get("NO_COLOR") and stream.isatty()


def device_label(path: Path) -> str:
    """A device is named after its file: `nyc-core-01.yaml` -> `nyc-core-01`."""
    return path.stem


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="netboxsync", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="check NetBox and Diode are reachable and the credentials work")

    p = sub.add_parser(
        "check", help="check devices (and their latest snapshots, if any) against NetBox"
    )
    _devices_arg(p)
    p.add_argument(
        "--snapshot",
        default="latest",
        help="with one device: snapshot file, or 'latest' (default) for the newest",
    )
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))

    p = sub.add_parser("collect", help="run every getter on devices and save their snapshots")
    _devices_arg(p)
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))
    p.add_argument("--session-log-dir", type=Path, default=Path("session_logs"))
    _workers_arg(p)

    p = sub.add_parser(
        "import-types",
        help="import device types from the community library into NetBox (write token)",
    )
    p.add_argument(
        "device_files",
        type=Path,
        nargs="*",
        metavar="DEVICE_FILE_OR_DIR",
        help="import these devices' models (from their latest snapshots); default: every "
        "device with a snapshot",
    )
    p.add_argument(
        "--snapshot-dir",
        type=Path,
        default=Path("snapshots"),
        help="import the models in each device's latest snapshot here (default: snapshots)",
    )
    p.add_argument(
        "--part-number",
        action="append",
        default=[],
        help="import this part number instead of the snapshots' models (repeatable)",
    )
    p.add_argument(
        "--manufacturer", default="Cisco", help="manufacturer of --part-number (default: Cisco)"
    )
    p.add_argument(
        "--library-ref",
        help="library commit (or branch) to use; default: the latest on master",
    )
    _type_args(p)
    p.add_argument(
        "--dry-run", action="store_true", help="say what would be imported, write nothing"
    )

    p = sub.add_parser(
        "ingest",
        help="onboard devices: collect, import device types, check, and send to NetBox (D36)",
    )
    _devices_arg(p)
    p.add_argument(
        "--snapshot",
        default="latest",
        help="with --no-collect and one device: snapshot file, or 'latest' (default)",
    )
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))
    p.add_argument(
        "--no-collect",
        action="store_true",
        help="don't connect to the devices; use their latest snapshots",
    )
    _workers_arg(p)
    p.add_argument("--session-log-dir", type=Path, default=Path("session_logs"))
    p.add_argument(
        "--library-ref",
        help="device type library commit (or branch); default: the latest on master",
    )
    _type_args(p)
    p.add_argument(
        "--verify-timeout",
        type=float,
        default=60.0,
        help="seconds to wait for NetBox to show the ingested device (default 60)",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="write the Diode requests as JSON, don't send"
    )
    p.add_argument("--dry-run-dir", type=Path, default=Path("dryrun"))
    p.add_argument(
        "--no-check", action="store_true", help="skip the NetBox check (only with --dry-run)"
    )
    return parser


def _devices_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "device_files",
        type=Path,
        nargs="+",
        metavar="DEVICE_FILE_OR_DIR",
        help="device files, run in the order given, or directories of them (alphabetical)",
    )


def _workers_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--workers", type=int, default=1, help="devices collected at once (default 1)")
    p.add_argument(
        "--check-hostname",
        action="store_true",
        help="fail a device whose hostname isn't its file's name (a listed domain aside); "
        "its snapshot isn't written (D43)",
    )


def _type_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--local-types",
        type=Path,
        help="directory of device type files in the library's format; they win over the "
        f"library (default: ./{LOCAL_TYPES_DIR} if it exists)",
    )
    p.add_argument(
        "--library-cache", type=Path, help="download cache (default: ~/.cache/netboxsync)"
    )


def _snapshot_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--snapshot", default="latest", help="snapshot file, or 'latest' (default) for the newest"
    )
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Before any Diode client exists: DiodeClient calls logging.basicConfig()
    # itself, which is a no-op once the root logger has a handler.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        ColourFormatter(LOG_FORMAT) if use_colour(sys.stderr) else logging.Formatter(LOG_FORMAT)
    )
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[handler])
    if args.command == "ingest" and args.no_check and not args.dry_run:
        log.error("--no-check is only allowed with --dry-run: nothing is sent unchecked")
        return EXIT_INPUT
    if args.command in ("ingest", "collect") and args.workers < 1:
        log.error("--workers must be at least 1")
        return EXIT_INPUT
    try:
        match args.command:
            case "ping":
                return _ping()
            case "check":
                return _check_command(args)
            case "collect":
                return _collect(args)
            case "import-types":
                return _import_types(args)
            case "ingest":
                return _ingest(args)
    except ConfigError as exc:
        log.error("%s", exc)
        return EXIT_INPUT
    except (NetBoxError, IngestError, CollectError, SnapshotError, LibraryError) as exc:
        log.error("%s", exc)
        return EXIT_FAILED
    raise AssertionError(f"unhandled command {args.command}")


def _ping() -> int:
    status = PynetboxReader.from_env().status()
    plugins = status.get("plugins") or {}
    log.info("NetBox %s reachable, token accepted", status.get("netbox-version", "?"))
    diode_plugin = plugins.get("netbox_diode_plugin")
    if diode_plugin:
        log.info("Diode NetBox plugin %s", diode_plugin)
    else:
        log.warning("Diode NetBox plugin not listed in NetBox status: %s", sorted(plugins))
    client = connect()
    log.info("Diode login succeeded")
    try:
        client.check_channel()
    finally:
        client.close()
    log.info("Diode gRPC channel connected")
    return EXIT_OK


def _report(label: str, report: CheckReport) -> None:
    for line in report.creates:
        log.info("%s: will create %s", label, line)
    for line in report.updates:
        log.info("%s: will update %s", label, line)
    for line in report.warnings:
        log.warning("%s: %s", label, line)
    for line in report.errors:
        log.error("%s: %s", label, line)


def _check(
    device_file: DeviceFile, label: str, inp: IngestInput | None, reader: NetBoxReader
) -> int:
    report = check_device_file(device_file, reader)
    if inp is not None and report.ok:
        # Device checks look up the site and rack, so only once they're right.
        check_snapshot(inp, reader, report)
    _report(label, report)
    if not report.ok:
        log.error("%s: check failed (%d errors)", label, len(report.errors))
        return EXIT_FAILED
    log.info("%s: check passed", label)
    return EXIT_OK


def _check_command(args: argparse.Namespace) -> int:
    paths = device_paths(args.device_files)
    if args.snapshot != "latest" and len(paths) != 1:
        raise ConfigError("--snapshot FILE needs exactly one device file")
    args.settings = load_settings()
    return _over_devices(paths, "checked", lambda runs: _check_runs(args, runs))


def _check_runs(args: argparse.Namespace, runs: list[DeviceRun]) -> None:
    reader = PynetboxReader.from_env()
    for number, run in enumerate(runs, start=1):
        assert run.device_file is not None
        log.info("%s: [%d/%d] checking", run.label, number, len(runs))
        try:
            _, snapshot = _snapshot(args, run.device_file, run.label)
            inp: IngestInput | None = resolve(
                run.device_file, snapshot, reader, domains=args.settings.domains
            )
        except SnapshotError as exc:
            if args.snapshot != "latest":
                log.error("%s: %s", run.label, exc)
                run.fail("snapshot")
                continue
            log.warning("%s: %s; checking the device file only", run.label, exc)
            inp = None
        try:
            if _check(run.device_file, run.label, inp, reader) != EXIT_OK:
                run.fail("check")
        except NetBoxError as exc:
            log.error("%s: %s", run.label, exc)
            run.fail("check")


def _snapshot(
    args: argparse.Namespace, device_file: DeviceFile, label: str
) -> tuple[Path, Snapshot]:
    path = (
        latest_snapshot_path(args.snapshot_dir, label)
        if args.snapshot == "latest"
        else Path(args.snapshot)
    )
    snapshot = read_snapshot(path)
    if snapshot.device_label != label or snapshot.driver != device_file.driver:
        raise SnapshotError(
            f"{path} is {snapshot.device_label!r} ({snapshot.driver}), "
            f"not {label!r} ({device_file.driver})"
        )
    log.info("%s: using snapshot %s (collected %s)", label, path, snapshot.collected_at)
    return path, snapshot


def _collect(args: argparse.Namespace) -> int:
    args.settings = load_settings()
    return _over_devices(
        device_paths(args.device_files), "collected", lambda runs: _collect_runs(args, runs)
    )


def _collect_runs(args: argparse.Namespace, runs: list[DeviceRun]) -> None:
    log.info("collecting %d device(s), %d at a time", len(runs), args.workers)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(lambda nr: _collect_one(nr[1], args, nr[0], len(runs)), enumerate(runs, 1)))


def wanted_types(snapshots: Mapping[str, Snapshot]) -> dict[tuple[str, str], list[str]]:
    """(manufacturer, part number) -> the devices (and FEXes) that have it."""
    wanted: dict[tuple[str, str], list[str]] = {}
    for label, snapshot in snapshots.items():
        facts = snapshot.get("facts")
        model = model_of(snapshot)
        log.info("%s: %s %s", label, facts.vendor, model)
        wanted.setdefault((facts.vendor, model), []).append(label)
        for member in stack_members(snapshot)[1:]:
            # Every member's own type (D44).
            wanted.setdefault((facts.vendor, member.model), []).append(
                f"{label} switch {member.number}"
            )
        if snapshot.status("fexes") is GetterStatus.OK:
            for fex in snapshot.get("fexes"):
                if fex.model:
                    # A FEX's ports take their types from its own device type (D30).
                    wanted.setdefault((facts.vendor, fex.model), []).append(
                        f"{label} FEX {fex.fex_id}"
                    )
    return wanted


def short_models(snapshots: Mapping[str, Snapshot]) -> dict[tuple[str, str], str]:
    """(manufacturer, part number) -> `show version`'s model, where it differs
    (IOS leaves off the licence suffix): a type already in NetBox under it is
    used rather than imported (D29)."""
    found = {}
    for snapshot in snapshots.values():
        if short := short_model(snapshot):
            found[(snapshot.get("facts").vendor, model_of(snapshot))] = short
    return found


def neighbour_types(
    snapshots: Mapping[str, Snapshot], wanted: Mapping[tuple[str, str], list[str]]
) -> tuple[dict[tuple[str, str], list[str]], set[tuple[str, str]]]:
    """`wanted` plus the CDP neighbours' models, for placeholders (D41); and
    which of them only placeholders want, so the library missing them is fine."""
    merged = {key: list(labels) for key, labels in wanted.items()}
    for label, snapshot in snapshots.items():
        for part in sorted(cables.neighbour_models(snapshot)):
            merged.setdefault((cables.CISCO, part), []).append(f"{label} neighbour")
    return merged, set(merged) - set(wanted)


def _latest_snapshots(snapshot_dir: Path) -> dict[str, Snapshot]:
    """Each device's newest snapshot under `snapshot_dir`."""
    found = {}
    for folder in sorted(p for p in snapshot_dir.iterdir() if p.is_dir()):
        try:
            found[folder.name] = read_snapshot(latest_snapshot_path(snapshot_dir, folder.name))
        except SnapshotError as exc:
            log.warning("%s: skipped: %s", folder.name, exc)
    return found


def _local_types_dir(args: argparse.Namespace) -> Path | None:
    if args.local_types is not None:
        return Path(args.local_types)
    default = Path(LOCAL_TYPES_DIR)
    if default.is_dir():
        log.info("using local device types in ./%s", LOCAL_TYPES_DIR)
        return default
    return None


def _run_import(
    args: argparse.Namespace,
    wanted: dict[tuple[str, str], list[str]],
    reader: NetBoxReader,
    optional: set[tuple[str, str]] | None = None,
    short: Mapping[tuple[str, str], str] | None = None,
) -> bool:
    """Import what NetBox lacks; logs the outcome and returns whether it worked."""
    local_dir = _local_types_dir(args)
    local = load_local_types(local_dir) if local_dir else []
    source = TypeSource(Library(args.library_ref, cache_dir=args.library_cache), local)
    writer = None if args.dry_run else PynetboxWriter.from_env()
    report = import_types(
        wanted, source, reader, writer, optional=optional or set(), short_models=short
    )
    for line in report.skipped:
        log.info("%s", line)
    for line in report.imported:
        log.info("%s %s", "would import" if args.dry_run else "imported", line)
    for line in report.renamed:
        log.info("%s%s", "would be: " if args.dry_run else "", line)
    for line in report.warnings:
        log.warning("%s", line)
    for line in report.errors:
        log.error("%s", line)
    if not report.ok:
        log.error("import-types failed (%d errors)", len(report.errors))
    return report.ok


def _import_types(args: argparse.Namespace) -> int:
    if args.part_number and args.device_files:
        raise ConfigError("give device files or --part-number, not both")
    missing = False
    optional: set[tuple[str, str]] = set()
    short: dict[tuple[str, str], str] = {}
    if args.part_number:
        wanted: dict[tuple[str, str], list[str]] = {
            (args.manufacturer, pn): [] for pn in args.part_number
        }
    elif args.device_files:
        snapshots = {}
        for path in device_paths(args.device_files):
            label = device_label(path)
            try:
                snapshots[label] = read_snapshot(latest_snapshot_path(args.snapshot_dir, label))
            except SnapshotError as exc:
                log.error("%s: %s; collect it first", label, exc)
                missing = True
        wanted, optional = neighbour_types(snapshots, wanted_types(snapshots))
        short = short_models(snapshots)
    else:
        if not args.snapshot_dir.is_dir():
            raise ConfigError(
                f"{args.snapshot_dir}: no snapshots; collect first, or use --part-number"
            )
        latest = _latest_snapshots(args.snapshot_dir)
        wanted, optional = neighbour_types(latest, wanted_types(latest))
        short = short_models(latest)
        if not wanted:
            raise ConfigError(
                f"{args.snapshot_dir}: no snapshots; collect first, or use --part-number"
            )
    ok = _run_import(args, wanted, PynetboxReader.from_env(), optional, short) if wanted else True
    return EXIT_OK if ok and not missing else EXIT_FAILED


# -- ingest (D36) ------------------------------------------------------------


@dataclass
class DeviceRun:
    """One device's progress through an ingest run."""

    label: str
    path: Path
    device_file: DeviceFile | None = None
    snapshot_path: Path | None = None
    snapshot: Snapshot | None = None
    #: The step it failed at; None while it hasn't failed.
    failed_at: str | None = None
    exit_code: int = EXIT_OK
    done: bool = False
    warnings: int = 0
    errors: int = 0

    def fail(self, step: str, code: int = EXIT_FAILED) -> None:
        self.failed_at, self.exit_code = step, code

    @property
    def ok(self) -> bool:
        return self.failed_at is None


def device_paths(paths: Sequence[Path]) -> list[Path]:
    """Files as given, in order; a directory's *.yaml / *.yml files alphabetically."""
    found: list[Path] = []
    for path in paths:
        if path.is_dir():
            files = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml"))
            if not files:
                raise ConfigError(f"{path}: no device files (*.yaml) in it")
            found.extend(files)
        elif path.is_file():
            found.append(path)
        else:
            raise ConfigError(f"{path}: no such file or directory")
    labels: dict[str, Path] = {}
    for path in found:
        other = labels.setdefault(device_label(path), path)
        if other != path:
            raise ConfigError(
                f"{other} and {path} are both device {device_label(path)!r}; "
                "a device is named after its file"
            )
    return list(dict.fromkeys(found))


class _Tally(logging.Handler):
    """Counts each device's warnings and errors, for the summary."""

    def __init__(self, runs: Mapping[str, DeviceRun]) -> None:
        super().__init__(logging.WARNING)
        self.runs = runs

    def emit(self, record: logging.LogRecord) -> None:
        label = record.args[0] if isinstance(record.args, tuple) and record.args else None
        run = self.runs.get(label) if isinstance(label, str) else None
        if run is None:
            return
        if record.levelno >= logging.ERROR:
            run.errors += 1
        else:
            run.warnings += 1


def _collect_one(run: DeviceRun, args: argparse.Namespace, number: int, total: int) -> None:
    assert run.device_file is not None
    log.info("%s: [%d/%d] collecting", run.label, number, total)
    device_file = run.device_file
    try:
        # A fresh session each try: the old one can't be trusted (D8, D49).
        snapshot = retry(
            f"{run.label}: collect",
            lambda: collect(
                open_device(device_file, args.session_log_dir),
                DRIVERS[device_file.driver],
                run.label,
            ),
            collect_transient,
        )
        if not _hostname_ok(args, run, snapshot):
            return
        run.snapshot_path = write_snapshot(snapshot, args.snapshot_dir)
    except Exception as exc:  # one device's failure doesn't stop the rest (D36)
        log.error("%s: collect failed: %s", run.label, exc)
        log.debug("%s: collect traceback", run.label, exc_info=True)
        run.fail("collect")
        return
    run.snapshot = snapshot
    log.info("%s: snapshot written to %s", run.label, run.snapshot_path)
    failed = [n for n, r in snapshot.getters.items() if r.status is GetterStatus.ERROR]
    if failed:
        log.warning("%s: getters that failed: %s", run.label, ", ".join(failed))


def _hostname_ok(args: argparse.Namespace, run: DeviceRun, snapshot: Snapshot) -> bool:
    """With --check-hostname: the device is the one its file is named after (D43)."""
    if not args.check_hostname:
        return True
    hostname = snapshot.get("facts").hostname
    domains = args.settings.domains
    if strip_domain(hostname, domains).lower() == strip_domain(run.label, domains).lower():
        return True
    hint = "" if domains else "; if it's a domain, list it in netboxsync.yaml (D42)"
    log.error(
        "%s: the device's hostname is %r, not %r (--check-hostname); snapshot not written%s",
        run.label,
        hostname,
        run.label,
        hint,
    )
    run.fail("hostname")
    return False


def _over_devices(paths: list[Path], done: str, body: Callable[[list[DeviceRun]], None]) -> int:
    """Load each device file, run `body` on those that loaded, and sum up (D36).

    A device that fails is skipped by the steps after; the others carry on.
    """
    runs = {device_label(p): DeviceRun(device_label(p), p) for p in paths}
    tally = _Tally(runs)
    logging.getLogger().addHandler(tally)
    try:
        for run in runs.values():
            try:
                run.device_file = load_device_file(run.path)
            except ConfigError as exc:
                log.error("%s: %s", run.label, exc)
                run.fail("device file", EXIT_INPUT)
        loaded = [r for r in runs.values() if r.ok]
        if loaded:
            body(loaded)
    finally:
        logging.getLogger().removeHandler(tally)
    return _summary(list(runs.values()), done)


def _ingest(args: argparse.Namespace) -> int:
    paths = device_paths(args.device_files)
    if args.snapshot != "latest" and (len(paths) != 1 or not args.no_collect):
        raise ConfigError("--snapshot FILE needs --no-collect and exactly one device file")
    args.settings = load_settings()
    return _over_devices(paths, "ingested", lambda runs: _run_ingest(args, runs))


def _run_ingest(args: argparse.Namespace, runs: list[DeviceRun]) -> None:
    if args.no_collect:
        for run in (r for r in runs if r.ok):
            assert run.device_file is not None
            try:
                run.snapshot_path, run.snapshot = _snapshot(args, run.device_file, run.label)
            except SnapshotError as exc:
                log.error("%s: %s", run.label, exc)
                run.fail("snapshot")
                continue
            _hostname_ok(args, run, run.snapshot)
    else:
        _collect_runs(args, runs)

    ready = [r for r in runs if r.ok]
    if not ready:
        return
    reader = None if args.no_check else PynetboxReader.from_env()
    if reader is not None:
        snapshots = {r.label: r.snapshot for r in ready if r.snapshot is not None}
        try:
            wanted, optional = neighbour_types(snapshots, wanted_types(snapshots))
            _run_import(args, wanted, reader, optional, short_models(snapshots))
        except (LibraryError, NetBoxError, ConfigError) as exc:
            # A device whose type is still missing fails its own check (D36).
            log.error("import-types failed: %s", exc)

    args.hostnames = _hostnames(ready)
    run_id = new_run_id()
    for number, run in enumerate(ready, start=1):
        log.info("%s: [%d/%d] ingesting", run.label, number, len(ready))
        try:
            run.done = _ingest_one(args, run, reader, run_id)
        except (NetBoxError, IngestError) as exc:
            log.error("%s: %s", run.label, exc)
            run.fail("ingest")
            continue
        if not run.done:
            run.fail(run.failed_at or "ingest")


def _hostnames(runs: list[DeviceRun]) -> tuple[str, ...]:
    return tuple(r.snapshot.get("facts").hostname for r in runs if r.snapshot is not None)


def _others(args: argparse.Namespace, snapshot: Snapshot) -> tuple[str, ...]:
    """The run's other devices: no placeholders for them (D41)."""
    me = snapshot.get("facts").hostname
    return tuple(h for h in getattr(args, "hostnames", ()) if h != me)


def _summary(runs: list[DeviceRun], done: str) -> int:
    log.info("summary: %d device(s)", len(runs))
    for run in runs:
        counts = f"{run.errors} error(s), {run.warnings} warning(s)"
        if run.ok:
            log.info("  %-24s %s (%s)", run.label, done, counts)
        else:
            log.error("  %-24s failed at %s (%s)", run.label, run.failed_at, counts)
    failed = [r for r in runs if not r.ok]
    if failed:
        log.error("%d of %d device(s) failed", len(failed), len(runs))
    return max((r.exit_code for r in runs), default=EXIT_OK)


def _ingest_one(
    args: argparse.Namespace, run: DeviceRun, reader: NetBoxReader | None, run_id: str
) -> bool:
    """Check one device, then send it slice by slice; False when it stopped."""
    assert run.device_file is not None
    assert run.snapshot is not None
    assert run.snapshot_path is not None
    label, path = run.label, run.snapshot_path
    inp = resolve(
        run.device_file,
        run.snapshot,
        reader,
        domains=args.settings.domains,
        in_run=_others(args, run.snapshot),
    )
    if reader is not None and _check(run.device_file, label, inp, reader) != EXIT_OK:
        run.failed_at = "check"
        return False

    if args.dry_run:
        dry = DryRunIngester(args.dry_run_dir)
        sent = 0
        for s in ingest.SLICES:
            if s.write is not None:
                if reader is not None:
                    for action in s.write(inp, reader, None):
                        log.info("%s: dry run: %s", label, action)
                continue
            sent += send(dry, s.build(inp), run_id=run_id, device_label=label, snapshot=path)
        if sent:
            log.info("%s: dry run, %d request(s) written to %s", label, sent, args.dry_run_dir)
        return True

    assert reader is not None  # --no-check is refused without --dry-run
    client = connect()
    try:
        for s in ingest.SLICES:
            if s.write is not None:
                written = s.write(inp, reader, PynetboxWriter.from_env)
                if not written:
                    log.info("%s: %s: nothing to write", label, s.name)
                    continue
                for action in written:
                    log.info("%s: %s", label, action)
                log.info("%s: %s written through the NetBox API; reading it back", label, s.name)
            else:
                entities = s.build(inp)
                if not entities:
                    log.info("%s: %s: nothing to send", label, s.name)
                    continue
                send(client, entities, run_id=run_id, device_label=label, snapshot=path)
                log.info(
                    "%s: %s accepted by Diode (run %s); reading it back", label, s.name, run_id
                )
            problems = s.verify(inp, reader, args.verify_timeout)
            if problems:
                for problem in problems[:MAX_PROBLEMS]:
                    log.error("%s: %s", label, problem)
                if len(problems) > MAX_PROBLEMS:
                    log.error("%s: ... and %d more", label, len(problems) - MAX_PROBLEMS)
                log.error(
                    "%s: %s: NetBox doesn't match what was sent after %.0fs; Diode may still "
                    "be working, or rejected it: look up run %s in Diode. Later slices not sent",
                    label,
                    s.name,
                    args.verify_timeout,
                    run_id,
                )
                run.failed_at = f"slice {s.name!r}"
                return False
            log.info("%s: %s: NetBox matches what was sent", label, s.name)
    finally:
        client.close()
    return True


if __name__ == "__main__":
    sys.exit(main())
