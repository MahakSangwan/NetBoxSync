"""Read-only NetBox access (pynetbox) and the device-file check (D4).

Diode creates any object it is given a name for, so a typo in a device file
would silently become a new site, rack or role. `check_device_file` looks up
every reference object first: one that's missing is an error unless the
device file lists its kind under `create:`. A name that differs from an
existing object only by case is always an error.

This module never writes to NetBox: all writes go through Diode (D1), except
the device type import, which needs the write token (netbox_write, D26, D29).
"""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

import pynetbox

from netboxsync.config import Creatable, DeviceFile
from netboxsync.retry import RETRY_WINDOW, RetryingAdapter, mount
from netboxsync.tls import ca_file_from_env, warn_if_overridden

NETBOX_URL_ENV = "NETBOX_URL"
NETBOX_TOKEN_ENV = "NETBOX_TOKEN"
#: CA (or self-signed certificate) for NetBox's HTTPS, when not publicly trusted.
NETBOX_CA_FILE_ENV = "NETBOX_CA_FILE"
#: Unique custom field on devices holding the chassis serial: how Diode finds
#: a device again after its hostname changes (D18). Created in NetBox by hand.
CHASSIS_SERIAL_FIELD = "chassis_serial"
#: The interface's mode as the device reports it (D40).
PORT_MODE_FIELD = "port_mode"
#: vPC (D45): the device's domain and peer; an interface's vPC and peer-link.
VPC_DOMAIN_FIELD = "vpc_domain"
VPC_PEER_FIELD = "vpc_peer"
VPC_ID_FIELD = "vpc_id"
VPC_PEER_LINK_FIELD = "vpc_peer_link"
#: The interface the vPC peer-keepalive is received on (D46).
VPC_PEER_KEEPALIVE_FIELD = "vpc_peer_keepalive"
#: Host addresses looked up per request.
ADDRESS_BATCH = 50


class NetBoxError(Exception):
    """NetBox can't be reached, or isn't configured."""


@dataclass(frozen=True)
class Ref:
    """The parts of a NetBox object the check needs."""

    id: int
    name: str
    site_id: int | None = None
    location_id: int | None = None
    region_id: int | None = None
    slug: str | None = None
    #: A nested location's parent location.
    parent_id: int | None = None
    #: A rack's height and lowest unit number.
    u_height: int | None = None
    starting_unit: int | None = None


@dataclass(frozen=True)
class VirtualChassisRecord:
    id: int
    name: str
    master_id: int | None
    master: str | None


@dataclass(frozen=True)
class DeviceRecord:
    """A NetBox device, with its references by name (what the slices compare)."""

    id: int
    name: str
    serial: str
    chassis_serial: str | None
    status: str | None
    site_id: int | None
    site: str | None
    location: str | None
    rack_id: int | None
    rack: str | None
    position: float | None
    face: str | None
    role: str | None
    device_type_id: int | None
    device_type: str | None
    platform: str | None
    #: Addresses with their mask, e.g. "10.0.0.5/24".
    #: How a placeholder is told apart (D41): status planned, this description.
    description: str = ""
    #: Its virtual chassis (by name) and position in it (D44).
    virtual_chassis: str | None = None
    vc_position: int | None = None
    #: vPC custom fields (D45); the peer by name.
    vpc_domain: int | None = None
    vpc_peer: str | None = None
    primary_ip4: str | None = None
    primary_ip6: str | None = None


@dataclass(frozen=True)
class DeviceTypeRecord:
    id: int
    model: str
    manufacturer: str | None
    u_height: float
    is_full_depth: bool
    part_number: str | None = None
    #: None when NetBox doesn't say.
    interface_template_count: int | None = None


@dataclass(frozen=True)
class InterfaceRecord:
    """A NetBox interface: what slice 2 sends and reads back."""

    id: int
    name: str
    type: str | None
    enabled: bool
    mtu: int | None
    description: str
    #: The parent interface's name (sub-interfaces).
    parent: str | None
    #: The LAG (port-channel) it's a member of.
    lag: str | None = None
    #: Its primary MAC address, upper case.
    primary_mac: str | None = None
    #: 802.1Q mode (access, tagged, tagged-all) and VLANs, by VID.
    mode: str | None = None
    untagged_vlan: int | None = None
    tagged_vlans: tuple[int, ...] = ()
    #: The `port_mode` custom field (D40).
    port_mode: str | None = None
    #: vPC custom fields (D45).
    vpc_id: int | None = None
    vpc_peer_link: bool | None = None
    vpc_peer_keepalive: bool | None = None
    #: Its cable, and the (device, interface) at the cable's other end, or
    #: at the end of the path through any patch panels (D41).
    cable_id: int | None = None
    link_peer: tuple[str, str] | None = None
    connected: tuple[str, str] | None = None


@dataclass(frozen=True)
class IPAddressRecord:
    id: int
    #: With its mask, e.g. "10.0.0.5/24".
    address: str
    #: VRF name; None is the global table.
    vrf: str | None
    role: str | None
    #: The device and interface it's assigned to, if it's on a device interface.
    device_id: int | None
    device: str | None
    interface: str | None
    #: The FHRP group it's a virtual address of, if any (D48).
    fhrp_group_id: int | None = None


@dataclass(frozen=True)
class FHRPGroupRecord:
    id: int
    #: NetBox's value: "hsrp", "vrrp2", ...
    protocol: str
    group_id: int
    name: str


@dataclass(frozen=True)
class FHRPAssignmentRecord:
    id: int
    #: The FHRP group's NetBox id.
    group: int
    #: The device interface it's on; None for a VM interface.
    interface_id: int | None
    device: str | None
    interface: str | None
    priority: int


@dataclass(frozen=True)
class MACAddressRecord:
    id: int
    #: Upper case, colon separated, as NetBox writes it.
    mac: str
    #: The interface it's assigned to, if it's on a device interface.
    interface: str | None


@dataclass(frozen=True)
class VLANRecord:
    id: int
    vid: int
    name: str
    #: VLAN group name, if it's in one.
    group: str | None
    #: Site name, if it's assigned to one (deprecated in NetBox 4.6).
    site: str | None = None

    @property
    def is_global(self) -> bool:
        """Neither in a group nor at a site: the only VLANs NetBoxSync uses (D35)."""
        return self.group is None and self.site is None


@dataclass(frozen=True)
class VRFRecord:
    id: int
    name: str
    enforce_unique: bool


@dataclass(frozen=True)
class CustomFieldRecord:
    name: str
    object_types: frozenset[str]
    type: str | None
    unique: bool


class NetBoxReader(Protocol):
    def find(
        self, kind: Creatable, name: str, *, site_id: int | None = None, ignore_case: bool = False
    ) -> list[Ref]:
        """Objects of `kind` named `name` (in site `site_id`, if given)."""
        ...

    def get(self, kind: Creatable, object_id: int) -> Ref | None:
        """The object of `kind` with this ID, if there is one."""
        ...

    def status(self) -> dict[str, Any]:
        """NetBox's /api/status/ document."""
        ...

    def virtual_chassis(self, name: str) -> list[VirtualChassisRecord]:
        """Virtual chassis with exactly this name (D44)."""
        ...

    def devices(
        self,
        *,
        name: str | None = None,
        site_id: int | None = None,
        rack_id: int | None = None,
        chassis_serial: str | None = None,
        name_prefix: str | None = None,
        virtual_chassis_id: int | None = None,
    ) -> list[DeviceRecord]:
        """Devices matching every filter given; `name` and `name_prefix` ignore case."""
        ...

    def device_types(
        self, *, part_number: str | None = None, type_id: int | None = None
    ) -> list[DeviceTypeRecord]:
        """Device types matching every filter given; `part_number` is exact."""
        ...

    def custom_field(self, name: str) -> CustomFieldRecord | None: ...

    def interface_templates(self, device_type_id: int) -> dict[str, str]:
        """A device type's interface templates: name -> type."""
        ...

    def interfaces(self, device_id: int) -> list[InterfaceRecord]:
        """A device's interfaces."""
        ...

    def ip_addresses(
        self, *, addresses: Sequence[str] | None = None, device_id: int | None = None
    ) -> list[IPAddressRecord]:
        """IP addresses with any of these host addresses (any mask, any VRF), or on a device."""
        ...

    def vrfs(self, names: Sequence[str]) -> list[VRFRecord]:
        """VRFs with any of these names (exact)."""
        ...

    def mac_addresses(self, device_id: int) -> list[MACAddressRecord]:
        """The MAC addresses on a device's interfaces."""
        ...

    def vlans(self, vids: Sequence[int]) -> list[VLANRecord]:
        """Every VLAN with any of these VIDs, global or not."""
        ...

    def fhrp_groups(self, ids: Sequence[int]) -> list[FHRPGroupRecord]:
        """The FHRP groups with these NetBox ids."""
        ...

    def fhrp_assignments(
        self, *, groups: Sequence[int] | None = None, device_id: int | None = None
    ) -> list[FHRPAssignmentRecord]:
        """FHRP group assignments of any of these groups, or on a device's
        interfaces (a virtual chassis's members' too)."""
        ...


def api_from_env(token_env: str) -> Any:
    """A pynetbox API for NETBOX_URL with the token in `token_env`."""
    url = os.environ.get(NETBOX_URL_ENV)
    token = os.environ.get(token_env)
    if not url or not token:
        raise NetBoxError(f"set {NETBOX_URL_ENV} and {token_env}")
    api = pynetbox.api(url, token=token)
    # A silent connection (VPN or wifi drop) fails and is retried, not hung on (D49).
    mount(
        api.http_session,
        RetryingAdapter(
            lambda exc: NetBoxError(
                f"NetBox at {url} unreachable for {RETRY_WINDOW / 60:.0f} min: {exc}"
            )
        ),
    )
    try:
        ca_file = ca_file_from_env(NETBOX_CA_FILE_ENV)
    except FileNotFoundError as exc:
        raise NetBoxError(str(exc)) from exc
    if ca_file:
        api.http_session.verify = str(ca_file)
    warn_if_overridden(NETBOX_CA_FILE_ENV)
    return api


class PynetboxReader:
    def __init__(self, api: Any) -> None:
        self._api = api
        self._endpoints: dict[Creatable, Callable[[], Any]] = {
            Creatable.REGION: lambda: api.dcim.regions,
            Creatable.SITE: lambda: api.dcim.sites,
            Creatable.LOCATION: lambda: api.dcim.locations,
            Creatable.RACK: lambda: api.dcim.racks,
            Creatable.ROLE: lambda: api.dcim.device_roles,
        }

    @classmethod
    def from_env(cls) -> PynetboxReader:
        return cls(api_from_env(NETBOX_TOKEN_ENV))

    def find(
        self, kind: Creatable, name: str, *, site_id: int | None = None, ignore_case: bool = False
    ) -> list[Ref]:
        filters: dict[str, Any] = {"name__ie" if ignore_case else "name": name}
        if site_id is not None:
            filters["site_id"] = site_id
        try:
            records = list(self._endpoints[kind]().filter(**filters))
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox lookup of {kind.value} {name!r} failed: {exc}") from exc
        return [_ref(r.serialize()) for r in records]

    def get(self, kind: Creatable, object_id: int) -> Ref | None:
        try:
            record = self._endpoints[kind]().get(object_id)
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox lookup of {kind.value} #{object_id} failed: {exc}") from exc
        return _ref(record.serialize()) if record is not None else None

    def status(self) -> dict[str, Any]:
        try:
            return dict(self._api.status())
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox status failed: {exc}") from exc

    def devices(
        self,
        *,
        name: str | None = None,
        site_id: int | None = None,
        rack_id: int | None = None,
        chassis_serial: str | None = None,
        name_prefix: str | None = None,
        virtual_chassis_id: int | None = None,
    ) -> list[DeviceRecord]:
        filters: dict[str, Any] = {
            key: value
            for key, value in {
                "name__ie": name,
                "name__isw": name_prefix,
                "virtual_chassis_id": virtual_chassis_id,
                "site_id": site_id,
                "rack_id": rack_id,
                f"cf_{CHASSIS_SERIAL_FIELD}": chassis_serial,
            }.items()
            # An empty value would make NetBox fail (500), or match everything.
            if value is not None and value != ""
        }
        if not filters:
            raise ValueError("devices() needs at least one filter")
        records = self._list("devices", lambda: self._api.dcim.devices.filter(**filters))
        return [_device(dict(r)) for r in records]

    def virtual_chassis(self, name: str) -> list[VirtualChassisRecord]:
        records = self._list(
            "virtual chassis", lambda: self._api.dcim.virtual_chassis.filter(name=name)
        )
        return [
            VirtualChassisRecord(
                id=d["id"],
                name=d["name"],
                master_id=_nested(d.get("master"), "id"),
                master=_nested(d.get("master")),
            )
            for d in (dict(r) for r in records)
            if d.get("name") == name
        ]

    def device_types(
        self, *, part_number: str | None = None, type_id: int | None = None
    ) -> list[DeviceTypeRecord]:
        filters: dict[str, Any] = {}
        if part_number is not None:
            filters["part_number"] = part_number
        if type_id is not None:
            filters["id"] = type_id
        if not filters:
            raise ValueError("device_types() needs at least one filter")
        records = self._list("device types", lambda: self._api.dcim.device_types.filter(**filters))
        return [_device_type(dict(r)) for r in records]

    def custom_field(self, name: str) -> CustomFieldRecord | None:
        records = self._list(
            "custom fields", lambda: self._api.extras.custom_fields.filter(name=name)
        )
        for record in records:
            data = dict(record)
            if data.get("name") == name:
                return CustomFieldRecord(
                    name=name,
                    object_types=frozenset(data.get("object_types") or ()),
                    type=_value(data.get("type")),
                    unique=bool(data.get("unique")),
                )
        return None

    def interface_templates(self, device_type_id: int) -> dict[str, str]:
        records = self._list(
            "interface templates",
            lambda: self._api.dcim.interface_templates.filter(device_type_id=device_type_id),
        )
        templates = [dict(r) for r in records]
        return {t["name"]: _value(t.get("type")) for t in templates}

    def interfaces(self, device_id: int) -> list[InterfaceRecord]:
        records = self._list(
            "interfaces", lambda: self._api.dcim.interfaces.filter(device_id=device_id)
        )
        return [_interface(dict(r)) for r in records]

    def ip_addresses(
        self, *, addresses: Sequence[str] | None = None, device_id: int | None = None
    ) -> list[IPAddressRecord]:
        if device_id is not None:
            if addresses is not None:
                raise ValueError("ip_addresses() takes addresses or device_id, not both")
            records = self._list(
                "IP addresses",
                lambda: self._api.ipam.ip_addresses.filter(device_id=device_id),
            )
            return [_ip_address(dict(r)) for r in records]
        if addresses is None:
            raise ValueError("ip_addresses() needs addresses or device_id")
        found: list[IPAddressRecord] = []
        hosts = list(dict.fromkeys(addresses))
        # Several per request, but few enough to keep the URL short.
        for start in range(0, len(hosts), ADDRESS_BATCH):
            batch = hosts[start : start + ADDRESS_BATCH]
            records = self._list(
                "IP addresses", partial(self._api.ipam.ip_addresses.filter, address=batch)
            )
            found.extend(_ip_address(dict(r)) for r in records)
        return found

    def vrfs(self, names: Sequence[str]) -> list[VRFRecord]:
        if not names:
            return []
        records = self._list("VRFs", partial(self._api.ipam.vrfs.filter, name=list(names)))
        return [
            VRFRecord(
                id=r["id"],
                name=r["name"],
                enforce_unique=bool(r.get("enforce_unique")),
            )
            for r in (dict(x) for x in records)
        ]

    def fhrp_groups(self, ids: Sequence[int]) -> list[FHRPGroupRecord]:
        ids = sorted(set(ids))
        found: list[FHRPGroupRecord] = []
        for start in range(0, len(ids), ADDRESS_BATCH):
            batch = ids[start : start + ADDRESS_BATCH]
            records = self._list(
                "FHRP groups", partial(self._api.ipam.fhrp_groups.filter, id=batch)
            )
            found.extend(
                FHRPGroupRecord(
                    id=r["id"],
                    protocol=_value(r.get("protocol")),
                    group_id=r["group_id"],
                    name=r.get("name") or "",
                )
                for r in (dict(x) for x in records)
            )
        return found

    def fhrp_assignments(
        self, *, groups: Sequence[int] | None = None, device_id: int | None = None
    ) -> list[FHRPAssignmentRecord]:
        if (groups is None) == (device_id is None):
            raise ValueError("fhrp_assignments() takes groups or device_id")
        endpoint = self._api.ipam.fhrp_group_assignments
        if device_id is not None:
            calls = [partial(endpoint.filter, device_id=device_id)]
        else:
            ids = sorted(set(groups or ()))
            calls = [
                partial(endpoint.filter, group_id=ids[start : start + ADDRESS_BATCH])
                for start in range(0, len(ids), ADDRESS_BATCH)
            ]
        return [
            _fhrp_assignment(dict(r))
            for call in calls
            for r in self._list("FHRP assignments", call)
        ]

    def vlans(self, vids: Sequence[int]) -> list[VLANRecord]:
        vids = sorted(set(vids))
        found: list[VLANRecord] = []
        for start in range(0, len(vids), ADDRESS_BATCH):
            batch = vids[start : start + ADDRESS_BATCH]
            records = self._list("VLANs", partial(self._api.ipam.vlans.filter, vid=batch))
            found.extend(
                VLANRecord(
                    id=r["id"],
                    vid=r["vid"],
                    name=r["name"],
                    group=_nested(r.get("group")),
                    site=_nested(r.get("site")),
                )
                for r in (dict(x) for x in records)
            )
        return found

    def mac_addresses(self, device_id: int) -> list[MACAddressRecord]:
        records = self._list(
            "MAC addresses", partial(self._api.dcim.mac_addresses.filter, device_id=device_id)
        )
        found = []
        for r in (dict(x) for x in records):
            assigned = r.get("assigned_object")
            on_interface = r.get("assigned_object_type") == "dcim.interface"
            found.append(
                MACAddressRecord(
                    id=r["id"],
                    mac=str(r["mac_address"]).upper(),
                    interface=_nested(assigned) if on_interface else None,
                )
            )
        return found

    @staticmethod
    def _list(what: str, query: Callable[[], Any]) -> list[Any]:
        try:
            return list(query())
        except pynetbox.RequestError as exc:
            raise NetBoxError(f"NetBox lookup of {what} failed: {exc}") from exc


def _ref(data: dict[str, Any]) -> Ref:
    # serialize() turns nested objects into their IDs.
    return Ref(
        id=data["id"],
        name=data["name"],
        site_id=data.get("site"),
        location_id=data.get("location"),
        region_id=data.get("region"),
        slug=data.get("slug"),
        parent_id=data.get("parent"),
        u_height=data.get("u_height"),
        starting_unit=data.get("starting_unit"),
    )


def _value(choice: Any) -> Any:
    """A choice field's value: NetBox returns {"value": ..., "label": ...}."""
    return choice.get("value") if isinstance(choice, dict) else choice


def _nested(obj: Any, key: str = "name") -> Any:
    return obj.get(key) if isinstance(obj, dict) else None


def _device(data: dict[str, Any]) -> DeviceRecord:
    position = data.get("position")
    return DeviceRecord(
        id=data["id"],
        name=data.get("name") or "",
        serial=data.get("serial") or "",
        chassis_serial=(data.get("custom_fields") or {}).get(CHASSIS_SERIAL_FIELD),
        status=_value(data.get("status")),
        site_id=_nested(data.get("site"), "id"),
        site=_nested(data.get("site")),
        location=_nested(data.get("location")),
        rack_id=_nested(data.get("rack"), "id"),
        rack=_nested(data.get("rack")),
        position=float(position) if position is not None else None,
        face=_value(data.get("face")),
        role=_nested(data.get("role")),
        device_type_id=_nested(data.get("device_type"), "id"),
        device_type=_nested(data.get("device_type"), "model"),
        platform=_nested(data.get("platform")),
        primary_ip4=_nested(data.get("primary_ip4"), "address"),
        primary_ip6=_nested(data.get("primary_ip6"), "address"),
        description=data.get("description") or "",
        virtual_chassis=_nested(data.get("virtual_chassis")),
        vc_position=data.get("vc_position"),
        vpc_domain=(data.get("custom_fields") or {}).get(VPC_DOMAIN_FIELD),
        vpc_peer=_nested((data.get("custom_fields") or {}).get(VPC_PEER_FIELD)),
    )


def _ip_address(data: dict[str, Any]) -> IPAddressRecord:
    assigned = data.get("assigned_object")
    on_interface = data.get("assigned_object_type") == "dcim.interface" and isinstance(
        assigned, dict
    )
    device = assigned.get("device") if on_interface and assigned else None
    return IPAddressRecord(
        id=data["id"],
        address=data["address"],
        vrf=_nested(data.get("vrf")),
        role=_value(data.get("role")) or None,
        device_id=_nested(device, "id"),
        device=_nested(device),
        interface=assigned.get("name") if on_interface and assigned else None,
        fhrp_group_id=(
            data.get("assigned_object_id")
            if data.get("assigned_object_type") == "ipam.fhrpgroup"
            else None
        ),
    )


def _fhrp_assignment(data: dict[str, Any]) -> FHRPAssignmentRecord:
    on_device = data.get("interface_type") == "dcim.interface"
    interface = data.get("interface") if on_device else None
    interface = interface if isinstance(interface, dict) else {}
    return FHRPAssignmentRecord(
        id=data["id"],
        group=int(_nested(data.get("group"), "id")),
        interface_id=data.get("interface_id") if on_device else None,
        device=_nested(interface.get("device")),
        interface=interface.get("name"),
        priority=int(data.get("priority") or 0),
    )


def _interface(data: dict[str, Any]) -> InterfaceRecord:
    return InterfaceRecord(
        id=data["id"],
        name=data["name"],
        type=_value(data.get("type")),
        enabled=bool(data.get("enabled", True)),
        mtu=data.get("mtu"),
        description=data.get("description") or "",
        parent=_nested(data.get("parent")),
        lag=_nested(data.get("lag")),
        primary_mac=_nested(data.get("primary_mac_address"), "mac_address"),
        mode=_value(data.get("mode")) or None,
        untagged_vlan=_nested(data.get("untagged_vlan"), "vid"),
        tagged_vlans=tuple(sorted(v["vid"] for v in data.get("tagged_vlans") or [])),
        port_mode=(data.get("custom_fields") or {}).get(PORT_MODE_FIELD) or None,
        vpc_id=(data.get("custom_fields") or {}).get(VPC_ID_FIELD),
        vpc_peer_link=(data.get("custom_fields") or {}).get(VPC_PEER_LINK_FIELD),
        vpc_peer_keepalive=(data.get("custom_fields") or {}).get(VPC_PEER_KEEPALIVE_FIELD),
        cable_id=_nested(data.get("cable"), "id"),
        link_peer=_far_interface(data.get("link_peers_type"), data.get("link_peers")),
        connected=_far_interface(
            data.get("connected_endpoints_type"), data.get("connected_endpoints")
        ),
    )


def _far_interface(kind: Any, ends: Any) -> tuple[str, str] | None:
    """(device, interface) when the far end is exactly one device interface."""
    if kind != "dcim.interface" or not isinstance(ends, list) or len(ends) != 1:
        return None
    end = ends[0]
    device = _nested(end.get("device")) if isinstance(end, dict) else None
    if not device or not end.get("name"):
        return None
    return (device, end["name"])


def _device_type(data: dict[str, Any]) -> DeviceTypeRecord:
    return DeviceTypeRecord(
        id=data["id"],
        model=data["model"],
        manufacturer=_nested(data.get("manufacturer")),
        u_height=float(data.get("u_height", 1.0)),
        is_full_depth=bool(data.get("is_full_depth", True)),
        part_number=data.get("part_number") or None,
        interface_template_count=data.get("interface_template_count"),
    )


@dataclass
class CheckReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: What the ingest will create.
    creates: list[str] = field(default_factory=list)
    #: Existing objects the ingest will change, and how.
    updates: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class _Missing:
    """A reference object that doesn't exist and may be created."""


MISSING = _Missing()


def check_device_file(device_file: DeviceFile, reader: NetBoxReader) -> CheckReport:
    report = CheckReport()
    df = device_file

    def lookup(
        kind: Creatable, name: str, site: Ref | _Missing | None = None
    ) -> Ref | _Missing | None:
        """A Ref, MISSING (will be created), or None (an error was reported)."""
        where = ""
        if isinstance(site, _Missing):
            # Its site doesn't exist yet, so neither can it.
            if kind in df.create:
                report.creates.append(f"{kind.value} {name!r} (in new site {df.site!r})")
                return MISSING
            report.errors.append(
                f"{kind.value} {name!r}: its site {df.site!r} will be created, so it can't "
                f"exist yet; add '{kind.value}' to create"
            )
            return None
        site_id = site.id if site is not None else None
        if site is not None:
            where = f" in site {site.name!r}"

        found = reader.find(kind, name, site_id=site_id)
        if len(found) == 1:
            if kind in df.create:
                report.warnings.append(
                    f"{kind.value} {name!r} exists{where}; 'create' isn't needed for it"
                )
            return found[0]
        if len(found) > 1:
            report.errors.append(
                f"{kind.value} {name!r} matches {len(found)} objects{where}; can't tell which"
            )
            return None

        near = sorted({r.name for r in reader.find(kind, name, site_id=site_id, ignore_case=True)})
        if near:
            report.errors.append(
                f"{kind.value} {name!r} not found{where}, but NetBox has "
                f"{', '.join(repr(n) for n in near)}: names must match exactly"
            )
            return None
        if kind in df.create:
            report.creates.append(f"{kind.value} {name!r}{where}")
            return MISSING
        report.errors.append(
            f"{kind.value} {name!r} not found in NetBox{where}; fix the name, or add "
            f"'{kind.value}' to create if it's new"
        )
        return None

    region = lookup(Creatable.REGION, df.region) if df.region else None
    site = lookup(Creatable.SITE, df.site)

    if isinstance(site, Ref) and df.region:
        if isinstance(region, Ref) and site.region_id != region.id:
            report.errors.append(
                f"site {df.site!r} exists but isn't in region {df.region!r}; "
                "fix the region, or leave it out"
            )
        elif region is MISSING:
            report.errors.append(
                f"site {df.site!r} exists, so its region can't be the new region {df.region!r}"
            )

    location = None
    if df.location and site is not None:
        location = lookup(Creatable.LOCATION, df.location, site)

    if df.rack and site is not None:
        rack = lookup(Creatable.RACK, df.rack, site)
        if isinstance(rack, Ref) and df.location:
            if isinstance(location, Ref) and rack.location_id != location.id:
                report.errors.append(
                    f"rack {df.rack!r} exists but isn't in location {df.location!r}"
                )
            elif location is MISSING:
                report.errors.append(
                    f"rack {df.rack!r} exists, so its location can't be the new "
                    f"location {df.location!r}"
                )

    lookup(Creatable.ROLE, df.role)

    return report
