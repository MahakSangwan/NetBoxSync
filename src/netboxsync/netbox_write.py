"""The only direct writes to NetBox: importing device types (D29).

Diode can't create component templates (its DeviceType has no interfaces,
console ports or bays), so device types are written through the NetBox API
with NETBOX_WRITE_TOKEN (D26). Everything else still goes through Diode.
"""

from collections.abc import Callable
from typing import Any, Protocol

import pynetbox

from netboxsync.netbox import NetBoxError, api_from_env

#: Token with write access; used only by import-types (and, later, prune).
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

    @staticmethod
    def _call[T](what: str, call: Callable[[], T]) -> T:
        try:
            return call()
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox {what} failed: {exc.error or exc}") from exc
