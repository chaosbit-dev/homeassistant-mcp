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
    """Normalise a string, comma-separated string or list into a list of ids."""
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


def group_targets(data: dict[str, Any]) -> dict[str, list[str]]:
    """Group-target keys present in ``data`` mapped to their validated ids.

    Raises TargetError for any id that does not match the allowed pattern, before
    anything is interpolated into a template.
    """
    found: dict[str, list[str]] = {}
    for key, (_, pattern) in GROUP_KEYS.items():
        if key not in data:
            continue
        ids = split_ids(data[key])
        for tid in ids:
            if not pattern.fullmatch(tid):
                raise TargetError(f"invalid {key} {tid!r}: must match {pattern.pattern}")
        if ids:
            found[key] = ids
    return found


def target_keys(data: dict[str, Any]) -> list[str]:
    """Names of the target keys present in ``data`` (never their values)."""
    return [k for k in ("entity_id", *GROUP_KEYS) if k in data]


async def resolve_targets(ha: HomeAssistantClient, data: dict[str, Any]) -> list[str]:
    """Concrete entity ids a call with ``data`` would target.

    Unions explicit ``entity_id`` values with the entities of each group target. The result
    is a superset of what a service acts on (HA also filters by domain and features).
    """
    groups = group_targets(data)  # validates before rendering
    resolved = [e for e in split_ids(data.get("entity_id")) if e != "all"]
    if groups:
        parts = [f"{GROUP_KEYS[key][0]}('{tid}')" for key, ids in groups.items() for tid in ids]
        template = "{{ (" + " + ".join(parts) + ") | to_json }}"
        try:
            raw = await ha.render_template(template)
            found = json.loads(raw)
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
    error: str | None = None,
) -> None:
    """Write one audit line. Logs domain, service, target keys and ids; never ``data`` values.

    ``ids`` is None when resolution was not possible (logged as ``resolved=unknown``).
    """
    if ids is None:
        resolved = "resolved=unknown"
    else:
        shown = ", ".join(repr(i) for i in ids[:AUDIT_ID_LIMIT])
        more = f" (+{len(ids) - AUDIT_ID_LIMIT} more)" if len(ids) > AUDIT_ID_LIMIT else ""
        resolved = f"resolved={len(ids)} ids=[{shown}]{more}"
    line = "%s %r target_keys=%s %s dry_run=%s"
    args = (tool, f"{domain}.{service}", keys, resolved, dry_run)
    if error is None:
        _audit.info(line, *args)
    else:
        _audit.warning(line + " FAILED error=%s", *args, error)
