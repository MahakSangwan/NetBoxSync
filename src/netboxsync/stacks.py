"""IOS switch stacks as NetBox virtual chassis (D44)."""

import re

#: NetBox's placeholder in component template names (v4.6.0 dcim/constants.py).
VC_POSITION_RE = re.compile(r"\{vc_position(?::([^}]*))?\}")
#: A member's own port: three numbers, the first the switch number. Names
#: starting with plain "Ethernet" are NX-OS's (and FEX types', D30): left alone.
_MEMBER_PORT = re.compile(r"^(?!Ethernet\d)([A-Za-z-]+)1/(\d+/\d+)$")


def template_name(name: str) -> str:
    """ "GigabitEthernet1/0/1" -> "GigabitEthernet{vc_position:1}/0/1"; others as they are.

    NetBox fills the placeholder in when it creates a device: its position in a
    virtual chassis, else 1. So one type names any stack member's ports (D44).
    """
    m = _MEMBER_PORT.match(name)
    return f"{m.group(1)}{{vc_position:1}}/{m.group(2)}" if m else name


def resolve(name: str, position: int | None = None) -> str:
    """A template name as NetBox makes it for a device at `position` (None: no
    virtual chassis), as `_resolve_vc_position` does in v4.6.0."""

    def fill(m: re.Match[str]) -> str:
        if position is not None:
            return str(position)
        return m.group(1) if m.group(1) is not None else "0"

    return VC_POSITION_RE.sub(fill, name)


def resolve_templates(templates: dict[str, str], position: int | None = None) -> dict[str, str]:
    return {resolve(name, position): type_ for name, type_ in templates.items()}
