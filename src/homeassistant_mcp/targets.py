"""Service-call target resolution and audit logging.

A service call whose data carries ``label_id``, ``area_id``, ``floor_id`` or ``device_id``
acts on every entity HA resolves from it. These helpers resolve such targets up front
(through the template API) so callers can show them, and write one audit line per call.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant_mcp.client import HomeAssistantClient

_audit = logging.getLogger("homeassistant_mcp.audit")

_SLUG = re.compile(r"^[a-z0-9_\-]+$")
_HEX = re.compile(r"^[0-9a-f]+$")

# data key -> (HA template helper, allowed id pattern)
GROUP_KEYS: dict[str, tuple[str, re.Pattern[str]]] = {
    "label_id": ("label_entities", _SLUG),
    "area_id": ("area_entities", _SLUG),
    "floor_id": ("floor_entities", _SLUG),
    "device_id": ("device_entities", _HEX),
}

AUDIT_ID_LIMIT = 20


class TargetError(ValueError):
    """A target id is invalid, or resolution failed."""


def describe_error(exc: BaseException) -> str:
    """Exception type and HTTP status only: HA error bodies can echo service data."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} status={exc.response.status_code}"
    return type(exc).__name__


def split_ids(value: Any) -> list[str]:
    """Normalise an ``entity_id`` value (string, comma-separated string or list) to a list.

    Only ``entity_id`` is comma-split: HA's ``cv.entity_ids`` splits a string on commas.
    Group ids go through :func:`group_ids` instead.
    """
    items: Iterable[Any]
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, list | tuple):
        items = value
    else:
        items = [value]
    return [s for s in (str(i).strip() for i in items) if s]


def group_ids(value: Any) -> list[str]:
    """Normalise a ``label_id``/``area_id``/``floor_id``/``device_id`` value to a list.

    HA validates these with ``All(ensure_list, [str])``: a string becomes a one-item list
    and is never split or stripped, so ``"kitchen,bath"`` is one (nonexistent) area id.
    """
    if value is None:
        return []
    items = value if isinstance(value, list | tuple) else [value]
    return [s for s in (str(i) for i in items) if s]


def is_match_all(value: str) -> bool:
    """True for HA's ``ENTITY_MATCH_ALL`` (``"all"``), which HA compares case-insensitively.

    ``cv.comp_entity_ids`` is ``Any(entity_ids, All(Lower, Any("all", "none")))``, so
    ``ALL`` and ``All`` target every entity of the domain exactly as ``all`` does.
    """
    return value.strip().lower() == "all"


def entity_targets(value: Any) -> tuple[list[str], bool]:
    """Explicit entity ids in an ``entity_id`` value, and whether it targets ``all``."""
    ids = split_ids(value)
    return [e for e in ids if not is_match_all(e)], any(is_match_all(e) for e in ids)


def group_targets(data: dict[str, Any]) -> dict[str, list[str]]:
    """Group-target keys present in ``data`` mapped to their validated ids.

    Raises TargetError for any id that does not match the allowed pattern, before
    anything is interpolated into a template.
    """
    found: dict[str, list[str]] = {}
    for key, (_, pattern) in GROUP_KEYS.items():
        if key not in data:
            continue
        ids = group_ids(data[key])
        for tid in ids:
            if not pattern.fullmatch(tid):
                raise TargetError(f"invalid {key} {tid!r}: must match {pattern.pattern}")
        if ids:
            found[key] = ids
    return found


def target_keys(data: dict[str, Any]) -> list[str]:
    """Names of the target keys present in ``data`` (never their values)."""
    return [k for k in ("entity_id", *GROUP_KEYS) if k in data]


def _label_expansion(tid: str) -> str:
    """Template statements adding every entity a ``label_id`` of ``tid`` reaches.

    HA expands a label target three ways (``service.async_extract_referenced_entity_ids``):
    entities carrying the label, the entities of devices carrying it, and the entities of
    areas carrying it. ``label_entities()`` alone returns only the first, so the devices and
    areas are walked here too. ``area_entities()`` already includes the entities of devices
    in the area, as HA's area expansion does.
    """
    return (
        f"{{% set ns.e = ns.e + label_entities('{tid}') %}}"
        f"{{% for d in label_devices('{tid}') %}}"
        "{% set ns.e = ns.e + device_entities(d) %}{% endfor %}"
        f"{{% for a in label_areas('{tid}') %}}"
        "{% set ns.e = ns.e + area_entities(a) %}{% endfor %}"
    )


def build_template(groups: dict[str, list[str]]) -> str:
    """One template rendering every group target's entities as a JSON list.

    Ids must already be validated by :func:`group_targets`: they are interpolated as-is.
    Uses only the template globals (no helper-as-filter), so it renders on any HA that
    has the label helpers.
    """
    body = ["{% set ns = namespace(e=[]) %}"]
    for key, ids in groups.items():
        helper = GROUP_KEYS[key][0]
        for tid in ids:
            if key == "label_id":
                body.append(_label_expansion(tid))
            else:
                body.append(f"{{% set ns.e = ns.e + {helper}('{tid}') %}}")
    body.append("{{ ns.e | to_json }}")
    return "".join(body)


async def resolve_targets(ha: HomeAssistantClient, data: dict[str, Any]) -> list[str]:
    """Concrete entity ids a call with ``data`` would target.

    Unions explicit ``entity_id`` values with the entities of each group target, expanded
    the way HA expands them at call time. The result is a superset of what a service acts
    on (HA also filters by domain, features, entity category and hidden state).
    """
    groups = group_targets(data)  # validates before rendering
    resolved, _ = entity_targets(data.get("entity_id"))
    if groups:
        try:
            raw = await ha.render_template(build_template(groups))
            found = json.loads(raw)
            if not isinstance(found, list):
                raise TypeError("template did not render a list")
            resolved += [str(e) for e in found]
        except Exception as exc:
            raise TargetError(f"could not resolve group targets: {describe_error(exc)}") from exc
    return list(dict.fromkeys(resolved))


def audit_call(
    tool: str,
    domain: str,
    service: str,
    keys: list[str],
    ids: list[str] | None,
    *,
    dry_run: bool = False,
    match_all: bool = False,
    error: str | None = None,
) -> None:
    """Write one audit line. Logs domain, service, target keys and ids; never ``data`` values.

    ``ids`` is None when resolution was not possible (logged as ``resolved=unknown``).
    ``match_all`` marks an ``entity_id`` of ``all``, logged as ``resolved=all`` (plus any
    explicit or group ids alongside it) rather than as a count it cannot know.
    """
    listed = ""
    if ids is not None:
        shown = ", ".join(repr(i) for i in ids[:AUDIT_ID_LIMIT])
        more = f" (+{len(ids) - AUDIT_ID_LIMIT} more)" if len(ids) > AUDIT_ID_LIMIT else ""
        listed = f" ids=[{shown}]{more}"
    if match_all:
        resolved = "resolved=all" + (listed if ids else "")
    elif ids is None:
        resolved = "resolved=unknown"
    else:
        resolved = f"resolved={len(ids)}{listed}"
    line = "%s %r target_keys=%s %s dry_run=%s"
    args = (tool, f"{domain}.{service}", keys, resolved, dry_run)
    if error is None:
        _audit.info(line, *args)
    else:
        _audit.warning(line + " FAILED error=%s", *args, error)
