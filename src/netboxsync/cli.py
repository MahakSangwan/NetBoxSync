"""Command line: ping, check, collect, import-types, ingest.

Exit status: 0 success, 1 the run failed, 2 bad input (files or arguments).
"""

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from netboxsync import __version__, ingest
from netboxsync.collect import CollectError, collect, open_device
from netboxsync.config import ConfigError, DeviceFile, load_device_file
from netboxsync.device_types import import_types
from netboxsync.diode import DryRunIngester, IngestError, connect, new_run_id, send
from netboxsync.drivers import DRIVERS
from netboxsync.ingest import check_snapshot, resolve
from netboxsync.inputs import IngestInput
from netboxsync.library import Library, LibraryError, TypeSource, load_local_types
from netboxsync.netbox import (
    CheckReport,
    NetBoxError,
    NetBoxReader,
    PynetboxReader,
    check_device_file,
)
from netboxsync.netbox_write import PynetboxWriter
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
        "check", help="check a device file (and its latest snapshot, if any) against NetBox"
    )
    p.add_argument("device_file", type=Path)
    _snapshot_args(p)

    p = sub.add_parser("collect", help="run every getter on a device and save a snapshot")
    p.add_argument("device_file", type=Path)
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))
    p.add_argument("--session-log-dir", type=Path, default=Path("session_logs"))

    p = sub.add_parser(
        "import-types",
        help="import device types from the community library into NetBox (write token)",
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
    p.add_argument(
        "--local-types",
        type=Path,
        help="directory of device type files in the library's format; they win over the library",
    )
    p.add_argument(
        "--library-cache", type=Path, help="download cache (default: ~/.cache/netboxsync)"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="say what would be imported, write nothing"
    )

    p = sub.add_parser("ingest", help="send a snapshot to NetBox through Diode")
    p.add_argument("device_file", type=Path)
    _snapshot_args(p)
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


def _snapshot_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--snapshot", default="latest", help="snapshot file, or 'latest' (default) for the newest"
    )
    p.add_argument("--snapshot-dir", type=Path, default=Path("snapshots"))


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Before any Diode client exists: DiodeClient calls logging.basicConfig()
    # itself, which is a no-op once the root logger has a handler.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.command == "ingest" and args.no_check and not args.dry_run:
        log.error("--no-check is only allowed with --dry-run: nothing is sent unchecked")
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
    device_file = load_device_file(args.device_file)
    label = device_label(args.device_file)
    reader = PynetboxReader.from_env()
    try:
        _, snapshot = _snapshot(args, device_file, label)
    except SnapshotError as exc:
        if args.snapshot != "latest":
            raise
        log.warning("%s: %s; checking the device file only", label, exc)
        return _check(device_file, label, None, reader)
    return _check(device_file, label, resolve(device_file, snapshot, reader), reader)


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
    device_file = load_device_file(args.device_file)
    label = device_label(args.device_file)
    driver = DRIVERS[device_file.driver]
    device = open_device(device_file, args.session_log_dir)
    snapshot = collect(device, driver, label)
    path = write_snapshot(snapshot, args.snapshot_dir)
    failed = [n for n, r in snapshot.getters.items() if r.status is GetterStatus.ERROR]
    log.info("%s: snapshot written to %s", label, path)
    if failed:
        log.warning("%s: getters that failed: %s", label, ", ".join(failed))
    return EXIT_OK


def _wanted_types(args: argparse.Namespace) -> dict[tuple[str, str], list[str]]:
    """(manufacturer, part number) -> the devices that have it.

    From --part-number (no devices), else from each device's latest snapshot.
    """
    if args.part_number:
        return {(args.manufacturer, pn): [] for pn in args.part_number}
    if not args.snapshot_dir.is_dir():
        raise ConfigError(f"{args.snapshot_dir}: no snapshots; collect first, or use --part-number")
    wanted: dict[tuple[str, str], list[str]] = {}
    for folder in sorted(p for p in args.snapshot_dir.iterdir() if p.is_dir()):
        try:
            facts = read_snapshot(latest_snapshot_path(args.snapshot_dir, folder.name)).get("facts")
        except SnapshotError as exc:
            log.warning("%s: skipped: %s", folder.name, exc)
            continue
        log.info("%s: %s %s", folder.name, facts.vendor, facts.model)
        wanted.setdefault((facts.vendor, facts.model), []).append(folder.name)
        for fex_id, model in _fex_models(args.snapshot_dir, folder.name):
            # A FEX's ports take their types from its own device type (D30).
            wanted.setdefault((facts.vendor, model), []).append(f"{folder.name} FEX {fex_id}")
    if not wanted:
        raise ConfigError(f"{args.snapshot_dir}: no snapshots; collect first, or use --part-number")
    return wanted


def _fex_models(snapshot_dir: Path, label: str) -> list[tuple[int, str]]:
    snapshot = read_snapshot(latest_snapshot_path(snapshot_dir, label))
    if snapshot.status("fexes") is not GetterStatus.OK:
        return []
    return [(f.fex_id, f.model) for f in snapshot.get("fexes") if f.model]


def _import_types(args: argparse.Namespace) -> int:
    wanted = _wanted_types(args)
    local = load_local_types(args.local_types) if args.local_types else []
    source = TypeSource(Library(args.library_ref, cache_dir=args.library_cache), local)
    reader = PynetboxReader.from_env()
    writer = None if args.dry_run else PynetboxWriter.from_env()
    report = import_types(wanted, source, reader, writer)
    for line in report.skipped:
        log.info("%s", line)
    for line in report.imported:
        log.info("%s %s", "would import" if args.dry_run else "imported", line)
    for line in report.warnings:
        log.warning("%s", line)
    for line in report.errors:
        log.error("%s", line)
    if not report.ok:
        log.error("import-types failed (%d errors)", len(report.errors))
        return EXIT_FAILED
    return EXIT_OK


def _ingest(args: argparse.Namespace) -> int:
    device_file = load_device_file(args.device_file)
    label = device_label(args.device_file)
    path, snapshot = _snapshot(args, device_file, label)
    reader = None if args.no_check else PynetboxReader.from_env()
    inp = resolve(device_file, snapshot, reader)
    if reader is not None and _check(device_file, label, inp, reader) != EXIT_OK:
        return EXIT_FAILED

    run_id = new_run_id()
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
        return EXIT_OK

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
                return EXIT_FAILED
            log.info("%s: %s: NetBox matches what was sent", label, s.name)
    finally:
        client.close()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
