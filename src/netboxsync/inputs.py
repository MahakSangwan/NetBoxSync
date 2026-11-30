"""Everything one ingest works from: the device file, a snapshot, its device type."""

from dataclasses import dataclass
from typing import Any

from netboxsync.config import DeviceFile
from netboxsync.drivers import DRIVERS, Driver
from netboxsync.netbox import DeviceTypeRecord
from netboxsync.snapshot import Snapshot


@dataclass(frozen=True)
class IngestInput:
    device_file: DeviceFile
    snapshot: Snapshot
    #: The device's type in NetBox, found by part number (D29). None when it
    #: wasn't looked up (a dry run with --no-check) or isn't there; the device
    #: check reports the latter, so nothing is sent without it.
    device_type: DeviceTypeRecord | None = None

    @property
    def driver(self) -> Driver:
        return DRIVERS[self.snapshot.driver]

    @property
    def facts(self) -> Any:
        """The snapshot's facts (an IOSFacts or NXOSFacts); facts are always ok (D8)."""
        return self.snapshot.get("facts")
