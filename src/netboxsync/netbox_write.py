"""The only direct writes to NetBox, where Diode can't do the job (D1, D26).

- Device types (D29): Diode's DeviceType has no component templates; nor
  can it rename them for stacks (D44).
- Shared addresses (D33): Diode keeps one IP address per host address and
  VRF, so a second device's copy would move the first device's.
- Cables that CDP/LLDP contradict, and placeholders a device replaces (D41):
  Diode can't delete.
- A stack's virtual chassis master (D44): Diode matches a chassis by its
  master, so a new master after a failover would make it a second chassis.
- A stack member's ports (D44): Diode puts a device in its chassis only after
  creating it, so NetBox names its ports "1/..."; they're renumbered. Diode
  can't rename an interface: it finds one by name.

All use NETBOX_WRITE_TOKEN. Everything else goes through Diode.
"""

from collections.abc import Callable
from typing import Any, Protocol

import pynetbox

from netboxsync.netbox import NetBoxError, api_from_env

#: Token with write access: import-types, shared addresses (and, later, prune).
NETBOX_WRITE_TOKEN_ENV = "NETBOX_WRITE_TOKEN"

#: Template kinds by their pynetbox endpoint name under dcim.
TEMPLATE_ENDPOINTS = (
    "console_port_templates",
    "console_server_port_templates",
    "power_port_templates",
    "power_outlet_templates",
    "interface_templates",
    "module_bay_templates",
    "device_bay_templates",
)


class NetBoxWriter(Protocol):
    def manufacturer_id(self, name: str) -> int | None:
        """The manufacturer with exactly this name, if any."""
        ...

    def create_manufacturer(self, name: str, slug: str) -> int: ...

    def create_device_type(self, fields: dict[str, Any]) -> int: ...

    def create_templates(self, endpoint: str, records: list[dict[str, Any]]) -> dict[str, int]:
        """Create templates of one kind in one request; returns name -> id."""
        ...

    def delete_device_type(self, type_id: int) -> None:
        """Delete a device type and (NetBox cascades) its templates."""
        ...

    def rename_interface_templates(self, type_id: int, renames: dict[str, str]) -> None:
        """Rename a type's interface templates: old name -> new name (D44)."""
        ...


class AddressWriter(Protocol):
    def create_ip_address(self, fields: dict[str, Any]) -> int: ...

    def update_ip_address(self, address_id: int, fields: dict[str, Any]) -> None: ...


class FHRPWriter(Protocol):
    """FHRP groups, their assignments and virtual addresses (D48)."""

    def create_ip_address(self, fields: dict[str, Any]) -> int: ...

    def update_ip_address(self, address_id: int, fields: dict[str, Any]) -> None: ...

    def create_fhrp_group(self, fields: dict[str, Any]) -> int: ...

    def update_fhrp_group(self, group_id: int, fields: dict[str, Any]) -> None: ...

    def create_fhrp_assignment(self, fields: dict[str, Any]) -> int: ...

    def update_fhrp_assignment(self, assignment_id: int, fields: dict[str, Any]) -> None: ...


class CableWriter(Protocol):
    def delete_cable(self, cable_id: int) -> None:
        """Delete a cable; one already gone is fine."""
        ...


class PlaceholderWriter(Protocol):
    def delete_cable(self, cable_id: int) -> None: ...

    def delete_device(self, device_id: int) -> None:
        """Delete a placeholder device (D41); one already gone is fine."""
        ...


class StackWriter(Protocol):
    def set_master(self, chassis_id: int, device_id: int) -> None:
        """Make a member device its virtual chassis's master (D44)."""
        ...

    def rename_interfaces(self, renames: dict[int, str]) -> None:
        """Rename interfaces: id -> new name (D44)."""
        ...


class SliceWriter(AddressWriter, CableWriter, PlaceholderWriter, StackWriter, FHRPWriter, Protocol):
    """What the slices that write through the NetBox API need."""


class PynetboxWriter:
    def __init__(self, api: Any) -> None:
        self._api = api

    @classmethod
    def from_env(cls) -> PynetboxWriter:
        return cls(api_from_env(NETBOX_WRITE_TOKEN_ENV))

    def manufacturer_id(self, name: str) -> int | None:
        records = self._call(
            f"lookup of manufacturer {name!r}",
            lambda: list(self._api.dcim.manufacturers.filter(name=name)),
        )
        return next((r.id for r in records if r.name == name), None)

    def create_manufacturer(self, name: str, slug: str) -> int:
        record = self._call(
            f"creating manufacturer {name!r}",
            lambda: self._api.dcim.manufacturers.create(name=name, slug=slug),
        )
        return int(record.id)

    def create_device_type(self, fields: dict[str, Any]) -> int:
        record = self._call(
            f"creating device type {fields.get('model')!r}",
            lambda: self._api.dcim.device_types.create(**fields),
        )
        return int(record.id)

    def create_templates(self, endpoint: str, records: list[dict[str, Any]]) -> dict[str, int]:
        if endpoint not in TEMPLATE_ENDPOINTS:
            raise ValueError(f"unknown template endpoint {endpoint!r}")
        created = self._call(
            f"creating {endpoint.replace('_', ' ')}",
            lambda: getattr(self._api.dcim, endpoint).create(records),
        )
        return {r.name: int(r.id) for r in created}

    def delete_device_type(self, type_id: int) -> None:
        def delete() -> None:
            record = self._api.dcim.device_types.get(type_id)
            if record is not None:
                record.delete()

        self._call(f"deleting device type #{type_id}", delete)

    def rename_interface_templates(self, type_id: int, renames: dict[str, str]) -> None:
        def rename() -> None:
            templates = self._api.dcim.interface_templates.filter(device_type_id=type_id)
            updates = [
                {"id": t.id, "name": renames[t.name]} for t in templates if t.name in renames
            ]
            if updates:
                self._api.dcim.interface_templates.update(updates)

        self._call(f"renaming interface templates of device type #{type_id}", rename)

    def create_ip_address(self, fields: dict[str, Any]) -> int:
        record = self._call(
            f"creating IP address {fields.get('address')}",
            lambda: self._api.ipam.ip_addresses.create(**fields),
        )
        return int(record.id)

    def update_ip_address(self, address_id: int, fields: dict[str, Any]) -> None:
        self._call(
            f"updating IP address #{address_id}",
            lambda: self._api.ipam.ip_addresses.update([{"id": address_id, **fields}]),
        )

    def create_fhrp_group(self, fields: dict[str, Any]) -> int:
        record = self._call(
            f"creating FHRP group {fields.get('protocol')} {fields.get('group_id')}",
            lambda: self._api.ipam.fhrp_groups.create(**fields),
        )
        return int(record.id)

    def update_fhrp_group(self, group_id: int, fields: dict[str, Any]) -> None:
        self._call(
            f"updating FHRP group #{group_id}",
            lambda: self._api.ipam.fhrp_groups.update([{"id": group_id, **fields}]),
        )

    def create_fhrp_assignment(self, fields: dict[str, Any]) -> int:
        record = self._call(
            f"assigning FHRP group #{fields.get('group')}",
            lambda: self._api.ipam.fhrp_group_assignments.create(**fields),
        )
        return int(record.id)

    def update_fhrp_assignment(self, assignment_id: int, fields: dict[str, Any]) -> None:
        self._call(
            f"updating FHRP group assignment #{assignment_id}",
            lambda: self._api.ipam.fhrp_group_assignments.update([{"id": assignment_id, **fields}]),
        )

    def set_master(self, chassis_id: int, device_id: int) -> None:
        self._call(
            f"setting virtual chassis #{chassis_id}'s master",
            lambda: self._api.dcim.virtual_chassis.update(
                [{"id": chassis_id, "master": device_id}]
            ),
        )

    def delete_device(self, device_id: int) -> None:
        def delete() -> None:
            record = self._api.dcim.devices.get(device_id)
            if record is not None:
                record.delete()

        self._call(f"deleting device #{device_id}", delete)

    def rename_interfaces(self, renames: dict[int, str]) -> None:
        updates = [{"id": i, "name": name} for i, name in renames.items()]
        if updates:
            self._call("renaming interfaces", lambda: self._api.dcim.interfaces.update(updates))

    def delete_cable(self, cable_id: int) -> None:
        def delete() -> None:
            record = self._api.dcim.cables.get(cable_id)
            if record is not None:
                record.delete()

        self._call(f"deleting cable #{cable_id}", delete)

    @staticmethod
    def _call[T](what: str, call: Callable[[], T]) -> T:
        try:
            return call()
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox {what} failed: {exc.error or exc}") from exc
