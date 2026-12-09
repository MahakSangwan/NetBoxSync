"""Importing device types from the library into NetBox (D29).

A device gets its interfaces, console ports and bays from its type's
templates when NetBox creates it, so the type must be imported before the
device is ingested. Types are found by manufacturer and part number, the same
way the device check looks them up.

A type NetBox already has is left alone: changing templates doesn't change
devices that already exist, and NetBox's copy may have been edited on purpose.
A type whose import fails halfway is deleted again, so a retry starts clean.
"""

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from netboxsync.library import LibraryError, TypeDefinition, TypeSource
from netboxsync.netbox import NetBoxError, NetBoxReader
from netboxsync.netbox_write import NetBoxWriter
from netboxsync.stacks import template_name

log = logging.getLogger(__name__)

#: Device type fields copied from a definition. `manufacturer` is looked up.
DEVICE_TYPE_FIELDS = frozenset(
    {
        "model",
        "slug",
        "part_number",
        "u_height",
        "is_full_depth",
        "airflow",
        "weight",
        "weight_unit",
        "subdevice_role",
        "exclude_from_utilization",
        "description",
        "comments",
    }
)

#: Component kinds imported, in order (power outlets refer to power ports):
#: library key -> (endpoint, fields copied).
COMPONENTS: dict[str, tuple[str, frozenset[str]]] = {
    "console-ports": (
        "console_port_templates",
        frozenset({"name", "label", "type", "description"}),
    ),
    "console-server-ports": (
        "console_server_port_templates",
        frozenset({"name", "label", "type", "description"}),
    ),
    "power-ports": (
        "power_port_templates",
        frozenset({"name", "label", "type", "maximum_draw", "allocated_draw", "description"}),
    ),
    "power-outlets": (
        "power_outlet_templates",
        frozenset({"name", "label", "type", "power_port", "feed_leg", "description"}),
    ),
    "interfaces": (
        "interface_templates",
        frozenset(
            {
                "name",
                "label",
                "type",
                "enabled",
                "mgmt_only",
                "description",
                "poe_mode",
                "poe_type",
                "rf_role",
            }
        ),
    ),
    "module-bays": (
        "module_bay_templates",
        frozenset({"name", "label", "position", "description"}),
    ),
    "device-bays": ("device_bay_templates", frozenset({"name", "label", "description"})),
}

#: Keys dropped without a warning: images aren't imported, and NetBox 4.6 has
#: no is_powered or module bay types.
_IGNORED = frozenset({"manufacturer", "front_image", "rear_image", "is_powered"})
_IGNORED_COMPONENT_FIELDS = frozenset({"module_bay_types"})


@dataclass(frozen=True)
class PreparedType:
    definition: TypeDefinition
    fields: dict[str, Any]
    #: library key -> template records, in COMPONENTS order.
    components: dict[str, list[dict[str, Any]]]
    #: What the import leaves out.
    dropped: list[str]

    def summary(self) -> str:
        counts = [f"{len(v)} {k.replace('-', ' ')}" for k, v in self.components.items() if v]
        return ", ".join(counts) or "no components"


def prepare(definition: TypeDefinition) -> PreparedType:
    data = definition.data
    fields = {k: v for k, v in data.items() if k in DEVICE_TYPE_FIELDS}
    dropped = []
    components: dict[str, list[dict[str, Any]]] = {}
    for key, value in data.items():
        if key in DEVICE_TYPE_FIELDS or key in _IGNORED or key in COMPONENTS:
            continue
        if isinstance(value, list):
            dropped.append(f"{len(value)} {key.replace('-', ' ')}")
        else:
            dropped.append(f"field {key!r}")
    for key, (_, allowed) in COMPONENTS.items():
        records = []
        unsupported: set[str] = set()
        for item in data.get(key) or []:
            record = {k: v for k, v in item.items() if k in allowed}
            if key == "interfaces" and isinstance(record.get("name"), str):
                record["name"] = template_name(record["name"])  # stack members (D44)
            records.append(record)
            unsupported |= {
                k
                for k in item
                if k not in allowed and k not in _IGNORED_COMPONENT_FIELDS and not k.startswith("_")
            }
        components[key] = records
        dropped.extend(f"{key} field {k!r}" for k in sorted(unsupported))
    return PreparedType(definition, fields, components, dropped)


@dataclass
class ImportReport:
    imported: list[str] = field(default_factory=list)
    #: Already in NetBox, left alone.
    skipped: list[str] = field(default_factory=list)
    #: Types NetBox has whose interface templates were renamed for stacks (D44).
    renamed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


#: Devices named in a message before the rest are counted.
MAX_DEVICES_SHOWN = 5


def _used_by(devices: Sequence[str]) -> str:
    """ " (used by sw1, sw2)", for errors and warnings; empty without devices."""
    if not devices:
        return ""
    names = sorted(set(devices))
    shown = ", ".join(names[:MAX_DEVICES_SHOWN])
    if len(names) > MAX_DEVICES_SHOWN:
        shown += f" and {len(names) - MAX_DEVICES_SHOWN} more"
    return f" (used by {shown})"


def import_types(
    wanted: Mapping[tuple[str, str], Sequence[str]],
    source: TypeSource,
    reader: NetBoxReader,
    writer: NetBoxWriter | None,
    *,
    optional: Collection[tuple[str, str]] = (),
    short_models: Mapping[tuple[str, str], str] | None = None,
) -> ImportReport:
    """Import each (manufacturer, part number) NetBox doesn't have yet.

    `wanted` maps each to the devices (labels) that have it, named in errors
    and warnings; empty for a part number asked for by hand. With `writer`
    None nothing is written: the report says what would be. An `optional`
    one the library can't give is skipped, not an error: only placeholders
    want it, and they fall back to a generic type (D41). `short_models` maps
    one to the device's `show version` model where that's shorter (no
    licence suffix): a type NetBox has under that part number is used, as
    ingest's check finds it too, not imported again.
    """
    report = ImportReport()
    for (manufacturer, part_number), devices in sorted(wanted.items()):
        what = f"{manufacturer} {part_number}"
        who = _used_by(devices)
        short = (short_models or {}).get((manufacturer, part_number))
        existing: list[Any] = []
        for pn in dict.fromkeys(p for p in (part_number, short) if p):
            existing = [
                t
                for t in reader.device_types(part_number=pn)
                if t.manufacturer == manufacturer and t.part_number == pn
            ]
            if existing:
                break
        if len(existing) > 1:
            report.errors.append(
                f"{what}: NetBox has {len(existing)} device types with this part number ("
                + ", ".join(f"#{t.id} {t.model!r}" for t in existing)
                + f"); delete the extra ones{who}"
            )
            continue
        if existing:
            t = existing[0]
            report.skipped.append(f"{what}: already in NetBox as #{t.id} {t.model!r}")
            if t.part_number != part_number:
                report.warnings.append(
                    f"{what}: NetBox's #{t.id} {t.model!r} has part number "
                    f"{t.part_number!r} (show version's model), used as is; set it to "
                    f"{part_number!r} in NetBox{who}"
                )
            _rename_for_stacks(t.id, what, reader, writer, report)
            if t.interface_template_count == 0:
                report.warnings.append(
                    f"{what}: NetBox's type #{t.id} {t.model!r} has no interfaces, so its "
                    "devices won't get any; if Diode created it, delete it (and its "
                    f"devices) and import again{who}"
                )
            continue
        try:
            prepared = prepare(source.find(manufacturer, part_number))
        except LibraryError as exc:
            if (manufacturer, part_number) in optional:
                report.skipped.append(
                    f"{what}: not imported ({exc}); its placeholders get the generic type{who}"
                )
            else:
                report.errors.append(f"{exc}{who}")
            continue
        if prepared.definition.note:
            report.warnings.append(f"{what}: {prepared.definition.note}{who}")
        if prepared.dropped:
            report.warnings.append(
                f"{what}: not imported from {prepared.definition.source}: "
                + ", ".join(prepared.dropped)
                + who
            )
        line = (
            f"{what}: {prepared.fields['model']!r} from {prepared.definition.source} "
            f"({prepared.summary()})"
        )
        if writer is None:
            report.imported.append(line)
            continue
        try:
            _write(prepared, writer)
        except NetBoxError as exc:
            report.errors.append(f"{what}: {exc}{who}")
            continue
        report.imported.append(line)
    return report


def _rename_for_stacks(
    type_id: int,
    what: str,
    reader: NetBoxReader,
    writer: NetBoxWriter | None,
    report: ImportReport,
) -> None:
    """Give a type NetBox has the `{vc_position}` template names an import gives (D44)."""
    renames = {
        name: template_name(name)
        for name in reader.interface_templates(type_id)
        if template_name(name) != name
    }
    if not renames:
        return
    first, then = next(iter(renames.items()))
    line = (
        f"{what}: {len(renames)} interface template(s) renamed for stacks ({first} -> {then}, ...)"
    )
    if writer is not None:
        writer.rename_interface_templates(type_id, renames)
    report.renamed.append(line)


def _write(prepared: PreparedType, writer: NetBoxWriter) -> None:
    manufacturer = prepared.definition.manufacturer
    manufacturer_id = writer.manufacturer_id(manufacturer)
    if manufacturer_id is None:
        manufacturer_id = writer.create_manufacturer(manufacturer, slugify(manufacturer))
        log.info("created manufacturer %r", manufacturer)
    type_id = writer.create_device_type({**prepared.fields, "manufacturer": manufacturer_id})
    try:
        power_ports: dict[str, int] = {}
        for key, (endpoint, _) in COMPONENTS.items():
            records = [{**r, "device_type": type_id} for r in prepared.components[key]]
            if key == "power-outlets":
                records = [_link_power_port(r, power_ports) for r in records]
            if not records:
                continue
            created = writer.create_templates(endpoint, records)
            if key == "power-ports":
                power_ports = created
    except Exception:
        log.warning("removing the half-imported device type #%d", type_id)
        writer.delete_device_type(type_id)
        raise


def _link_power_port(record: dict[str, Any], power_ports: dict[str, int]) -> dict[str, Any]:
    name = record.get("power_port")
    if name is None:
        return record
    if name not in power_ports:
        raise NetBoxError(f"power outlet {record['name']!r} refers to unknown power port {name!r}")
    return {**record, "power_port": power_ports[name]}
