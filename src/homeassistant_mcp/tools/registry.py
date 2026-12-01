"""Registry tools (v2) — entity/device/area registry reads, writes, and delete.

HA's registry lives only on the WebSocket API; REST cannot read `area_id` /
`disabled_by` / `unique_id`, and cannot mutate them at all. These tools ride the
same ephemeral-per-op client as person management (`ha_ws.py`).

Gating (see `docs/registry-write-tools.md` §3):
- Reads (`ha_list_config_entries`, `ha_get_registry`) are ungated.
- Writes require `HA_REGISTRY_WRITE_ENABLED`, which defaults **off** — a registry
  change can break every reference in the system. Every write is audit-logged.
- Changing an `entity_id` is reference-checked: HA does not rewrite references,
  so a rename silently breaks automations/scripts/scenes pointing at the old id.
  The check fails closed — if it cannot run, the rename is refused.
- `ha_delete_config_entry` is double-gated: it needs
  `HA_REGISTRY_DESTRUCTIVE_ENABLED` on top of the write gate, and stays dry-run
  until `confirm=True`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx
from mcp.server.mcpserver import Context  # noqa: TC002 — MCPServer resolves annotations at runtime
from mcp.types import ToolAnnotations

from homeassistant_mcp.ha_ws import HomeAssistantWSError
from homeassistant_mcp.labels import LABEL_ID_ERROR, valid_label_id
from homeassistant_mcp.server import mcp

if TYPE_CHECKING:
    from homeassistant_mcp.client import HomeAssistantClient
    from homeassistant_mcp.config import Settings
    from homeassistant_mcp.ha_ws import HomeAssistantWebSocketClient

_audit = logging.getLogger("homeassistant_mcp.audit")

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

WRITE_ACTION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)

DESTRUCTIVE_ACTION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

# Registry item types whose *configuration* names an entity_id, and which therefore
# break when that entity_id changes. Areas/devices link by id, not entity_id, so a
# rename does not disturb them — they are excluded on purpose.
_REFERENCING_TYPES = ("automation", "script", "scene", "group")


def _get_ws(ctx: Context[Any, Any]) -> HomeAssistantWebSocketClient:
    ws: HomeAssistantWebSocketClient = ctx.request_context.lifespan_context["ha_ws"]
    return ws


def _get_rest(ctx: Context[Any, Any]) -> HomeAssistantClient:
    """The REST client. Needed because config-entry DELETE has no WS command."""
    ha: HomeAssistantClient = ctx.request_context.lifespan_context["ha"]
    return ha


def _get_settings(ctx: Context[Any, Any]) -> Settings:
    settings: Settings = ctx.request_context.lifespan_context["settings"]
    return settings


def _write_gate(ctx: Context[Any, Any], op: str) -> str | None:
    """Return an error string if registry writes are disabled, else None.

    Checked BEFORE any socket is opened, so a disabled server never presents an
    admin-capable connection at all.
    """
    if not _get_settings(ctx).registry_write_enabled:
        _audit.warning("registry.%s REFUSED — registry writes disabled (kill switch)", op)
        return (
            f"Refused: registry {op} is disabled. Registry write ops are gated by "
            "`HA_REGISTRY_WRITE_ENABLED`, which is currently off (it ships off by "
            "default because registry changes can break references system-wide)."
        )
    return None


def _destructive_gate(ctx: Context[Any, Any], op: str) -> str | None:
    """Return an error string unless BOTH gates are open, else None.

    Deliberately independent of :func:`_write_gate` — a destructive op must clear
    the write gate *and* this one, so turning registry writes on for a rename does
    not silently also enable integration deletion.
    """
    if not _get_settings(ctx).registry_destructive_enabled:
        _audit.warning("registry.%s REFUSED — destructive ops disabled (second gate)", op)
        return (
            f"Refused: registry {op} is a DESTRUCTIVE op and is disabled. It requires "
            "`HA_REGISTRY_DESTRUCTIVE_ENABLED` (currently off) in addition to "
            "`HA_REGISTRY_WRITE_ENABLED`."
        )
    return None


def _normalize_area_id(area_id: str) -> str | None:
    """Map the empty string to None so a caller can *clear* an area assignment.

    HA distinguishes an absent key ("leave alone") from an explicit null ("clear"),
    but a tool parameter cannot be "absent" — so empty string is the clear signal.
    """
    cleaned = area_id.strip()
    return cleaned or None


async def _check_entity_references(
    ws: HomeAssistantWebSocketClient, entity_id: str
) -> tuple[dict[str, list[str]], str | None]:
    """Find config that references ``entity_id``. Returns (references, error).

    A non-None error means the check could not be completed — callers must treat
    that as a refusal, not as "no references found".
    """
    try:
        related = await ws.search_related("entity", entity_id)
    except HomeAssistantWSError as exc:
        return {}, str(exc)
    found = {kind: ids for kind, ids in related.items() if kind in _REFERENCING_TYPES and ids}
    return found, None


def _format_references(references: dict[str, list[str]]) -> str:
    parts = []
    for kind in sorted(references):
        ids = ", ".join(f"`{i}`" for i in references[kind])
        parts.append(f"- **{kind}** ({len(references[kind])}): {ids}")
    return "\n".join(parts)


# --- Batch writes -------------------------------------------------------------------------
#
# One shared helper for the tools that take `str | list[str]`. A single id keeps the
# original direct-apply path; more than one id previews first (`dry_run=True`) and
# applies only on `dry_run=False`. Each target registry is read once per batch.

BATCH_LIMIT = 100

# (target id, its current registry row) -> (before, after, changes), or None when the row
# cannot be planned. An empty `changes` means "No change".
_Plan = Callable[[str, dict[str, Any]], tuple[Any, Any, dict[str, Any]] | None]


def _as_targets(value: list[str]) -> tuple[list[str], str | None]:
    """Strip an id list. Returns (ids, error); malformed or repeated ids are refused.

    Quietly dropping a bad item would narrow the batch (a two-item list could become one
    target and skip the preview), so anything unusual refuses instead.
    """
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return [], f"every id must be a non-empty string (got {item!r})."
        if item.strip() in ids:
            return [], f"duplicate id `{item.strip()}` in the list."
        ids.append(item.strip())
    return ids, None


def _show(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "—"
    if isinstance(value, list):
        return _format_label_ids(value)
    return f"`{value}`" if isinstance(value, str) else str(value)


def _audit_summary(
    op: str, targets: int, applied: int, failed: int, dry_run: bool | None, note: str = ""
) -> None:
    """One summary line per batch. Own helper rather than `targets.audit_call`: that one is
    shaped for service calls (domain.service, resolved ids) and has no applied/failed
    counts or registry before/after values, which the registry audit format needs."""
    line = "registry.%s targets=%d applied=%d failed=%d dry_run=%s %s"
    log = _audit.warning if note else _audit.info
    log(line, op, targets, applied, failed, dry_run, note)


def _batch_size_gate(op: str, count: int) -> str | None:
    if count > BATCH_LIMIT:
        _audit.warning(
            "registry.%s REFUSED targets=%d — over the %d limit", op, count, BATCH_LIMIT
        )
        _audit_summary(op, count, 0, 0, None, "REFUSED")
        return f"Refused: {count} targets exceeds the batch limit of {BATCH_LIMIT}. Split it up."
    return None


def _log_target(
    op: str, kind: str, target: str, before: Any, after: Any, changing: bool, dry_run: bool
) -> None:
    """One audit line per target, whether it changes or not, preview or apply."""
    _audit.info(
        "registry.%s %s=%r before=%r after=%r%s dry_run=%s",
        op,
        kind,
        target,
        before,
        after,
        "" if changing else " (unchanged)",
        dry_run,
    )


async def _run_batch(
    ctx: Context[Any, Any],
    op: str,
    kind: str,
    targets: list[str],
    plan: _Plan,
    *,
    dry_run: bool,
    problems: list[str] | None = None,
) -> str:
    """Plan every target against ONE read of its registry, then preview or apply.

    Everything is validated before the first write: any unknown target, unplannable row or
    caller-supplied problem refuses the whole batch. On apply, a failing target is recorded
    and the rest continue.
    """
    ws = _get_ws(ctx)
    key = "entity_id" if kind == "entity" else "id"
    try:
        listed = await (
            ws.list_entity_registry() if kind == "entity" else ws.list_device_registry()
        )
    except Exception as exc:
        _audit.warning("registry.%s FAILED reading %s registry: %s", op, kind, exc)
        _audit_summary(op, len(targets), 0, 0, dry_run, "FAILED reading registry")
        return f"Error reading {kind} registry: {exc}"
    rows = {str(r[key]): r for r in listed if r.get(key)}

    issues = list(problems or [])
    unknown = [t for t in targets if t not in rows]
    if unknown:
        issues.append(f"unknown {kind} id(s) {', '.join(f'`{t}`' for t in unknown)}")
    planned: list[tuple[str, Any, Any, dict[str, Any]]] = []
    unreadable: list[str] = []
    for target in targets:
        if target not in rows:
            continue
        try:
            step = plan(target, rows[target])
        except Exception:
            step = None
        if step is None:
            unreadable.append(target)
        else:
            planned.append((target, *step))
    if unreadable:
        issues.append(
            f"could not read the current value of {kind} {', '.join(f'`{t}`' for t in unreadable)}"
        )
    if issues:
        _audit.warning("registry.%s REFUSED targets=%d — %s", op, len(targets), "; ".join(issues))
        _audit_summary(op, len(targets), 0, 0, dry_run, "REFUSED")
        return f"Refused, nothing written: {'; '.join(issues)}."

    changing = [p for p in planned if p[3]]
    lines = [
        f"- `{t}`: {_show(b)} → {_show(a)}" if c else f"- `{t}`: No change ({_show(b)})"
        for t, b, a, c in planned
    ]
    unchanged = len(planned) - len(changing)
    if dry_run:
        for target, before, after, changes in planned:
            _log_target(op, kind, target, before, after, bool(changes), True)
        _audit_summary(op, len(planned), 0, 0, True)
        return (
            f"Preview of {op} ({len(planned)} targets, {len(changing)} would change, "
            f"{unchanged} unchanged). NOTHING was written. Re-call with `dry_run=False` "
            "to apply.\n\n" + "\n".join(lines)
        )

    failed: list[str] = []
    applied = 0
    for target, before, after, changes in planned:
        if not changes:
            _log_target(op, kind, target, before, after, False, False)
            continue
        try:
            if kind == "entity":
                await ws.update_entity_registry(target, **changes)
            else:
                await ws.update_device_registry(target, **changes)
        except Exception as exc:
            _audit.warning(
                "registry.%s FAILED %s=%r before=%r after=%r error=%s",
                op,
                kind,
                target,
                before,
                after,
                exc,
            )
            failed.append(f"- `{target}`: {exc}")
            continue
        applied += 1
        _log_target(op, kind, target, before, after, True, False)
    _audit_summary(op, len(planned), applied, len(failed), False)
    report = (
        f"Applied {op}: {len(planned)} targets — {applied} applied, {unchanged} unchanged, "
        f"{len(failed)} failed.\n\n" + "\n".join(lines)
    )
    if failed:
        report += "\n\nFailed:\n" + "\n".join(failed)
    return report


def _parse_rename_items(items: list[Any]) -> tuple[dict[str, str], str | None]:
    """Validate a `[{id, name}, ...]` list. Returns ({id: name}, error)."""
    names: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            return {}, f"each rename item must be an object with `id` and `name` (got {item!r})."
        target, name = item.get("id"), item.get("name")
        if not isinstance(target, str) or not target.strip() or not isinstance(name, str):
            return {}, f"each rename item needs a string `id` and `name` (got {item!r})."
        if target.strip() in names:
            return {}, f"duplicate id `{target.strip()}` in the rename list."
        names[target.strip()] = name
    return names, None


@mcp.tool(annotations=READ_ONLY)
async def ha_list_config_entries(ctx: Context[Any, Any]) -> str:
    """List Home Assistant config entries (integration instances) with their entry_ids.

    READ-only and ungated. This is the tool for spotting DUPLICATE integrations —
    the same integration set up twice shows as two entries with the same `domain`
    and `title` but different `entry_id`s.

    The `entry_id` shown here is what `ha_delete_config_entry` takes.
    """
    ws = _get_ws(ctx)
    try:
        entries = await ws.list_config_entries()
    except HomeAssistantWSError as exc:
        return f"Error listing config entries: {exc}"

    if not entries:
        return "No config entries found."

    lines = [
        f"## Config entries ({len(entries)})",
        "",
        "| Title | Domain | Entry ID | State |",
        "| --- | --- | --- | --- |",
    ]

    def _sort_key(entry: dict[str, Any]) -> tuple[str, str]:
        return str(entry.get("domain", "")), str(entry.get("title", ""))

    for entry in sorted(entries, key=_sort_key):
        title = entry.get("title") or "—"
        domain = entry.get("domain") or "—"
        entry_id = entry.get("entry_id") or "—"
        state = entry.get("state") or "—"
        lines.append(f"| {title} | `{domain}` | `{entry_id}` | {state} |")

    # Duplicate detection is the whole point of this tool — surface it, don't make
    # the caller eyeball a long table.
    seen: dict[tuple[str, str], int] = {}
    for entry in entries:
        key = (str(entry.get("domain", "")), str(entry.get("title", "")))
        seen[key] = seen.get(key, 0) + 1
    dupes = [f"`{d}` / {t} x{n}" for (d, t), n in sorted(seen.items()) if n > 1]
    if dupes:
        lines.extend(["", f"**Possible duplicates:** {'; '.join(dupes)}"])

    return "\n".join(lines)


def _format_label_ids(labels: Any) -> str:
    if not labels:
        return "—"
    return ", ".join(f"`{label}`" for label in labels)


def _format_floor_id(floor_id: Any) -> str:
    return f"`{floor_id}`" if floor_id else "—"


def _merge_labels(current: list[str], add: list[str], remove: list[str]) -> list[str]:
    """current + add - remove, deduped, order kept."""
    drop = set(remove)
    merged: list[str] = []
    for label in [*current, *add]:
        if label not in drop and label not in merged:
            merged.append(label)
    return merged


@mcp.tool(annotations=READ_ONLY)
async def ha_get_registry(
    ctx: Context[Any, Any],
    kind: str = "entity",
    entity_id: str | None = None,
    search: str | None = None,
    limit: int = 50,
    label: str | None = None,
) -> str:
    """Read the entity, device, area, label, or floor registry — fields REST cannot see.

    READ-only and ungated. Returns `area_id`, `disabled_by`, `unique_id`, and
    `config_entry_id`, none of which are available over REST.

    `kind` is `entity` (default), `device`, `area`, `label`, or `floor`. Entity,
    device and area rows include their `labels`; `kind="label"` lists the labels
    themselves with the **`label_id` values** the label tools take. Use `kind="area"`
    to get **`area_id` values** (plus each area's floor), which `ha_list_areas` does not
    show but `ha_assign_entity_area` / `ha_assign_device_area` require. `kind="floor"`
    lists floors with the **`floor_id` values** `ha_assign_area_floor` takes.

    Pass `entity_id` for full detail on one entity. Otherwise `search` filters by
    substring against the id and name, capped at `limit` (the registry is large).

    Pass `label` (a `label_id`, not a name) with `kind` entity or device to keep only
    rows carrying that label. It applies before `search` and `limit`.

    Example: kind="area" to find an area_id; kind="entity", search="denon" to find
    duplicate or badly-named entities; kind="entity", label="holiday" to list every
    entity carrying the `holiday` label.
    """
    ws = _get_ws(ctx)
    kind = kind.strip().lower()
    if kind not in ("entity", "device", "area", "label", "floor"):
        return f"Error: `kind` must be one of entity, device, area, label, floor (got {kind!r})."
    if label is not None:
        if kind not in ("entity", "device"):
            return "Error: `label` filters entity and device rows only."
        if not valid_label_id(label):
            return LABEL_ID_ERROR

    try:
        if entity_id:
            entry = await ws.get_entity_registry_entry(entity_id)
            if not entry:
                return f"No registry entry for `{entity_id}`."
            lines = [f"## `{entity_id}`", ""]
            for field in (
                "name",
                "original_name",
                "platform",
                "area_id",
                "device_id",
                "config_entry_id",
                "unique_id",
                "disabled_by",
                "hidden_by",
                "entity_category",
            ):
                lines.append(f"- **{field}:** {entry.get(field) if entry.get(field) else '—'}")
            lines.append(f"- **labels:** {_format_label_ids(entry.get('labels'))}")
            return "\n".join(lines)

        if kind == "entity":
            rows = await ws.list_entity_registry()
        elif kind == "device":
            rows = await ws.list_device_registry()
        elif kind == "label":
            rows = await ws.list_label_registry()
        elif kind == "floor":
            rows = await ws.list_floor_registry()
        else:
            rows = await ws.list_area_registry()
    except HomeAssistantWSError as exc:
        return f"Error reading {kind} registry: {exc}"

    if label is not None:
        rows = [r for r in rows if label in (r.get("labels") or [])]
        if not rows:
            return (
                f"No {kind} registry entries with label {label!r}. "
                'List label ids with `ha_get_registry(kind="label")`.'
            )

    if search:
        needle = search.lower()
        rows = [
            r
            for r in rows
            if needle in str(r.get("entity_id", "")).lower()
            or needle in str(r.get("name") or "").lower()
            or needle in str(r.get("name_by_user") or "").lower()
            or needle in str(r.get("label_id") or "").lower()
            or needle in str(r.get("floor_id") or "").lower()
        ]

    if not rows:
        return f"No {kind} registry entries{f' matching {search!r}' if search else ''}."

    total = len(rows)
    truncated = total > limit
    rows = rows[:limit]

    if kind == "label":
        lines = [
            "| Label | Label ID | Color | Icon | Description |",
            "| --- | --- | --- | --- | --- |",
        ]
        for r in sorted(rows, key=lambda lb: str(lb.get("name", ""))):
            lines.append(
                f"| {r.get('name', '—')} | `{r.get('label_id', '—')}` | {r.get('color') or '—'} "
                f"| {r.get('icon') or '—'} | {r.get('description') or '—'} |"
            )
    elif kind == "floor":
        lines = ["| Floor | Floor ID | Level |", "| --- | --- | --- |"]
        for r in sorted(rows, key=lambda f: (f.get("level") is None, f.get("level") or 0)):
            level = r.get("level")
            lines.append(
                f"| {r.get('name', '—')} | `{r.get('floor_id', '—')}` "
                f"| {'—' if level is None else level} |"
            )
    elif kind == "area":
        lines = ["| Area | Area ID | Floor | Labels |", "| --- | --- | --- | --- |"]
        for r in sorted(rows, key=lambda a: str(a.get("name", ""))):
            lines.append(
                f"| {r.get('name', '—')} | `{r.get('area_id', '—')}` "
                f"| {_format_floor_id(r.get('floor_id'))} | {_format_label_ids(r.get('labels'))} |"
            )
    elif kind == "device":
        lines = [
            "| Device | Device ID | Area ID | Disabled | Labels |",
            "| --- | --- | --- | --- | --- |",
        ]
        for r in sorted(rows, key=lambda d: str(d.get("name_by_user") or d.get("name") or "")):
            name = r.get("name_by_user") or r.get("name") or "—"
            lines.append(
                f"| {name} | `{r.get('id', '—')}` | `{r.get('area_id') or '—'}` "
                f"| {r.get('disabled_by') or '—'} | {_format_label_ids(r.get('labels'))} |"
            )
    else:
        lines = [
            "| Entity ID | Name | Area ID | Disabled | Labels |",
            "| --- | --- | --- | --- | --- |",
        ]
        for r in sorted(rows, key=lambda e: str(e.get("entity_id", ""))):
            name = r.get("name") or r.get("original_name") or "—"
            lines.append(
                f"| `{r.get('entity_id', '—')}` | {name} | `{r.get('area_id') or '—'}` "
                f"| {r.get('disabled_by') or '—'} | {_format_label_ids(r.get('labels'))} |"
            )

    header = f"## {kind.title()} registry ({total})"
    footer = f"\n\n_Showing {limit} of {total}; narrow with `search`._" if truncated else ""
    return f"{header}\n\n" + "\n".join(lines) + footer


@mcp.tool(annotations=WRITE_ACTION)
async def ha_rename_entity(
    ctx: Context[Any, Any],
    entity_id: str | list[dict[str, str]],
    name: str | None = None,
    new_entity_id: str | None = None,
    force: bool = False,
    dry_run: bool | None = None,
) -> str:
    """Rename an entity's friendly name and/or change its entity_id.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged). Requires
    an admin HA token.

    `name` changes only the DISPLAY name — always safe, and the right choice for
    voice-readiness work ("Denon AVR X3800H 2" → "Living Room Receiver").

    `new_entity_id` changes the ACTUAL id and is the dangerous one: Home Assistant
    does NOT rewrite references, so every automation, script, scene, and dashboard
    pointing at the old id silently breaks. This tool refuses the change when it
    finds references, and lists them so you can fix them first. `force=True`
    overrides — only after you have handled every reference reported.

    Example: entity_id="media_player.denon_avr_x3800h", name="Living Room Receiver"

    BATCH (display names only): pass `entity_id` as a list of `{"id": ..., "name": ...}`
    objects. With more than one item nothing is written until you re-call with
    `dry_run=False` (the default previews each before/after). A list cannot be combined
    with `new_entity_id`; entity_id changes stay single-call. Max 100 per call.
    """
    gate = _write_gate(ctx, "rename_entity")
    if gate is not None:
        return gate

    if isinstance(entity_id, str) and dry_run is True:
        if new_entity_id is not None or name is None:
            return (
                "Refused: `dry_run=True` previews display-name changes only; an entity_id "
                "change is previewed by its reference check (omit `dry_run`)."
            )
        entity_id, name = [{"id": entity_id, "name": name}], None
    if isinstance(entity_id, list):
        if new_entity_id is not None:
            return (
                "Refused: batch rename changes display names only. `new_entity_id` "
                "(with its reference check) must be a single-entity call."
            )
        if name is not None:
            return "Error: in a batch, give each item its own `name`; omit the top-level `name`."
        names, bad = _parse_rename_items(entity_id)
        if bad is not None:
            return f"Error: {bad}"
        if not names:
            return "Error: provide at least one `{id, name}` item."
        if (size := _batch_size_gate("rename_entity", len(names))) is not None:
            return size
        if len(names) > 1 or dry_run is True:
            return await _run_batch(
                ctx,
                "rename_entity",
                "entity",
                list(names),
                lambda t, row: (
                    (row.get("name"), names[t], {"name": names[t]})
                    if row.get("name") != names[t]
                    else (row.get("name"), names[t], {})
                ),
                dry_run=dry_run is not False,
            )
        ((entity_id, name),) = names.items()

    if name is None and new_entity_id is None:
        return "Error: provide at least one of `name` or `new_entity_id`."

    ws = _get_ws(ctx)
    changes: dict[str, Any] = {}
    if name is not None:
        changes["name"] = name

    if new_entity_id is not None and new_entity_id != entity_id:
        if "." not in new_entity_id:
            return (
                f"Error: `new_entity_id` must be a full entity id like "
                f"`{entity_id.split('.')[0]}.new_name` (got {new_entity_id!r})."
            )
        if new_entity_id.split(".")[0] != entity_id.split(".")[0]:
            return (
                "Error: an entity's domain cannot change — "
                f"`{entity_id}` → `{new_entity_id}` crosses domains."
            )

        references, check_error = await _check_entity_references(ws, entity_id)
        if check_error is not None and not force:
            _audit.warning(
                "registry.rename_entity REFUSED entity_id=%r — reference check failed: %s",
                entity_id,
                check_error,
            )
            return (
                f"Refused: could not verify what references `{entity_id}`, so changing "
                f"its entity_id is unsafe (reference check failed: {check_error}). "
                "Re-call with `force=True` to override."
            )
        if references and not force:
            _audit.warning(
                "registry.rename_entity REFUSED entity_id=%r — %d referencing item(s)",
                entity_id,
                sum(len(v) for v in references.values()),
            )
            return (
                f"Refused: `{entity_id}` is referenced by config that HA will NOT "
                f"update automatically. Renaming its entity_id would break:\n\n"
                f"{_format_references(references)}\n\n"
                "Fix those references first, or pass `name` alone to change just the "
                "display name (always safe). `force=True` overrides."
            )
        changes["new_entity_id"] = new_entity_id

    _audit.info(
        "registry.rename_entity entity_id=%r name=%r new_entity_id=%r force=%s",
        entity_id,
        name,
        new_entity_id,
        force,
    )
    try:
        entry = await ws.update_entity_registry(entity_id, **changes)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.rename_entity FAILED entity_id=%r error=%s", entity_id, exc)
        return f"Error renaming entity: {exc}"

    final_id = entry.get("entity_id", changes.get("new_entity_id", entity_id))
    return (
        f"Updated `{entity_id}`\n"
        f"- **Name:** {entry.get('name') or name or '—'}\n"
        f"- **Entity ID:** `{final_id}`"
    )


@mcp.tool(annotations=WRITE_ACTION)
async def ha_assign_entity_area(
    ctx: Context[Any, Any],
    entity_id: str | list[str],
    area_id: str,
    dry_run: bool | None = None,
) -> str:
    """Assign an entity to an area (or clear it with an empty string).

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    `area_id` is the registry ID, not the display name — get it from
    `ha_get_registry(kind="area")`. Create a missing area with `ha_create_area`.
    Pass `area_id=""` to unassign the entity from its area.

    This overrides the area the entity would otherwise inherit from its device.

    `entity_id` may be a list (max 100). With more than one entity the call is a
    PREVIEW (each entity's current and new area) until re-called with `dry_run=False`.
    """
    gate = _write_gate(ctx, "assign_entity_area")
    if gate is not None:
        return gate

    ws = _get_ws(ctx)
    target = _normalize_area_id(area_id)
    if isinstance(entity_id, str) and dry_run is True:
        entity_id = [entity_id]
    if isinstance(entity_id, list):
        ids, bad = _as_targets(entity_id)
        if bad is not None:
            return f"Error: {bad}"
        if not ids:
            return "Error: provide at least one entity id."
        if (size := _batch_size_gate("assign_entity_area", len(ids))) is not None:
            return size
        if len(ids) > 1 or dry_run is True:
            return await _run_batch(
                ctx,
                "assign_entity_area",
                "entity",
                ids,
                lambda t, row: (
                    (row.get("area_id"), target, {"area_id": target})
                    if row.get("area_id") != target
                    else (row.get("area_id"), target, {})
                ),
                dry_run=dry_run is not False,
            )
        entity_id = ids[0]
    _audit.info("registry.assign_entity_area entity_id=%r area_id=%r", entity_id, target)
    try:
        entry = await ws.update_entity_registry(entity_id, area_id=target)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.assign_entity_area FAILED entity_id=%r error=%s", entity_id, exc)
        return f"Error assigning area: {exc}"

    if target is None:
        return f"Cleared the area assignment on `{entity_id}`."
    return f"Assigned `{entity_id}` to area `{entry.get('area_id', target)}`."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_disable_entity(
    ctx: Context[Any, Any],
    entity_id: str | list[str],
    disabled: bool = True,
    dry_run: bool | None = None,
) -> str:
    """Disable (or re-enable) an entity in the registry.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    A disabled entity stops updating and disappears from state queries, but is NOT
    deleted — pass `disabled=False` to bring it back. This is the safe way to
    retire a dead or duplicate entity without touching its integration.

    `entity_id` may be a list (max 100). With more than one entity the call is a
    PREVIEW (each entity's current and new `disabled_by`) until re-called with
    `dry_run=False`.
    """
    gate = _write_gate(ctx, "disable_entity")
    if gate is not None:
        return gate

    ws = _get_ws(ctx)
    # HA's convention: "user" marks a human-disabled entity; null re-enables it.
    disabled_by = "user" if disabled else None
    if isinstance(entity_id, str) and dry_run is True:
        entity_id = [entity_id]
    if isinstance(entity_id, list):
        ids, bad = _as_targets(entity_id)
        if bad is not None:
            return f"Error: {bad}"
        if not ids:
            return "Error: provide at least one entity id."
        if (size := _batch_size_gate("disable_entity", len(ids))) is not None:
            return size
        if len(ids) > 1 or dry_run is True:
            return await _run_batch(
                ctx,
                "disable_entity",
                "entity",
                ids,
                lambda t, row: (
                    row.get("disabled_by"),
                    disabled_by,
                    {"disabled_by": disabled_by} if row.get("disabled_by") != disabled_by else {},
                ),
                dry_run=dry_run is not False,
            )
        entity_id = ids[0]
    _audit.info("registry.disable_entity entity_id=%r disabled=%s", entity_id, disabled)
    try:
        await ws.update_entity_registry(entity_id, disabled_by=disabled_by)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.disable_entity FAILED entity_id=%r error=%s", entity_id, exc)
        return f"Error {'disabling' if disabled else 'enabling'} entity: {exc}"

    return f"{'Disabled' if disabled else 'Enabled'} `{entity_id}`."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_create_area(ctx: Context[Any, Any], name: str) -> str:
    """Create a new area (room/zone) in Home Assistant.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    Returns the new `area_id`, which is what `ha_assign_entity_area` and
    `ha_assign_device_area` take.

    Example: name="Kids Room"
    """
    gate = _write_gate(ctx, "create_area")
    if gate is not None:
        return gate

    ws = _get_ws(ctx)
    _audit.info("registry.create_area name=%r", name)
    try:
        area = await ws.create_area(name)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.create_area FAILED name=%r error=%s", name, exc)
        return f"Error creating area: {exc}"

    return f"Created area **{area.get('name', name)}** (`{area.get('area_id', '—')}`)"


@mcp.tool(annotations=WRITE_ACTION)
async def ha_rename_area(ctx: Context[Any, Any], area_id: str, name: str) -> str:
    """Rename an existing area.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    `area_id` comes from `ha_get_registry(kind="area")`. Renaming an area is safe:
    entities and devices link to the area by id, not by name.
    """
    gate = _write_gate(ctx, "rename_area")
    if gate is not None:
        return gate

    ws = _get_ws(ctx)
    _audit.info("registry.rename_area area_id=%r name=%r", area_id, name)
    try:
        area = await ws.update_area(area_id, name)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.rename_area FAILED area_id=%r error=%s", area_id, exc)
        return f"Error renaming area: {exc}"

    return f"Renamed area `{area_id}` to **{area.get('name', name)}**."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_create_floor(ctx: Context[Any, Any], name: str, level: int | None = None) -> str:
    """Create a new floor in Home Assistant.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    Returns the new `floor_id`, which `ha_assign_area_floor` takes. `level` orders
    floors (0 = ground floor, -1 = basement); omit it to leave it unset.

    Example: name="Upstairs", level=1
    """
    gate = _write_gate(ctx, "create_floor")
    if gate is not None:
        return gate

    name = name.strip()
    if not name:
        return "Error: `name` must not be empty."

    ws = _get_ws(ctx)
    _audit.info("registry.create_floor name=%r level=%r", name, level)
    try:
        floor = await ws.create_floor(name, level=level)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.create_floor FAILED name=%r error=%s", name, exc)
        return f"Error creating floor: {exc}"

    return f"Created floor **{floor.get('name', name)}** (`{floor.get('floor_id', '—')}`)"


@mcp.tool(annotations=WRITE_ACTION)
async def ha_assign_area_floor(ctx: Context[Any, Any], area_id: str, floor_id: str) -> str:
    """Assign an area to a floor.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    `area_id` comes from `ha_get_registry(kind="area")`, `floor_id` from
    `ha_get_registry(kind="floor")` (create one with `ha_create_floor`). Refuses an
    unknown area or floor. Pass `floor_id=""` to remove the area from its floor.
    """
    gate = _write_gate(ctx, "assign_area_floor")
    if gate is not None:
        return gate

    area_id = area_id.strip()
    new_floor = _normalize_area_id(floor_id)
    ws = _get_ws(ctx)
    try:
        areas = await ws.list_area_registry()
        floors = await ws.list_floor_registry() if new_floor is not None else []
    except HomeAssistantWSError as exc:
        _audit.warning("registry.assign_area_floor FAILED area_id=%r reading: %s", area_id, exc)
        return f"Error reading registries: {exc}"

    if not any(a.get("area_id") == area_id for a in areas):
        _audit.warning("registry.assign_area_floor REFUSED area_id=%r — unknown area", area_id)
        return (
            f'Refused: unknown area `{area_id}`. Use `ha_get_registry(kind="area")` for area ids.'
        )
    if new_floor is not None and not any(f.get("floor_id") == new_floor for f in floors):
        _audit.warning(
            "registry.assign_area_floor REFUSED area_id=%r — unknown floor %r", area_id, new_floor
        )
        return (
            f"Refused: unknown floor `{new_floor}`. "
            'Use `ha_get_registry(kind="floor")` for floor ids, or `ha_create_floor`.'
        )

    _audit.info("registry.assign_area_floor area_id=%r floor_id=%r", area_id, new_floor)
    try:
        await ws.update_area(area_id, floor_id=new_floor or "")
    except HomeAssistantWSError as exc:
        _audit.warning("registry.assign_area_floor FAILED area_id=%r error=%s", area_id, exc)
        return f"Error assigning area to floor: {exc}"

    if new_floor is None:
        return f"Removed area `{area_id}` from its floor."
    return f"Assigned area `{area_id}` to floor `{new_floor}`."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_update_area_labels(
    ctx: Context[Any, Any],
    area_id: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
) -> str:
    """Add and/or remove labels on one area.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    HA replaces the whole `labels` list on update, so this tool reads the area's current
    labels, computes current + add - remove (deduped, order kept) and sends the full
    merged list. Takes `label_id`s (see `ha_get_registry(kind="label")`), not names.
    Refuses an unknown area or label id; skips the write when nothing would change.
    Single area only — no batch.
    """
    gate = _write_gate(ctx, "update_area_labels")
    if gate is not None:
        return gate

    area_id = area_id.strip()
    add = [a.strip() for a in add or [] if a.strip()]
    remove = [r.strip() for r in remove or [] if r.strip()]
    if not add and not remove:
        return "Error: provide at least one label id in `add` or `remove`."

    ws = _get_ws(ctx)
    try:
        known = {
            str(lb["label_id"]) for lb in await ws.list_label_registry() if lb.get("label_id")
        }
        unknown = [a for a in add if a not in known]
        if unknown:
            _audit.warning(
                "registry.update_area_labels REFUSED area_id=%r — unknown label id(s) %r",
                area_id,
                unknown,
            )
            return (
                f"Refused: unknown label id(s) {', '.join(f'`{u}`' for u in unknown)}. "
                'Use `ha_get_registry(kind="label")` for ids, or `ha_create_label`.'
            )
        entry = next((a for a in await ws.list_area_registry() if a.get("area_id") == area_id), {})
    except HomeAssistantWSError as exc:
        _audit.warning("registry.update_area_labels FAILED area_id=%r reading: %s", area_id, exc)
        return f"Error reading area labels: {exc}"

    if not entry or not isinstance(entry.get("labels"), list):
        _audit.warning(
            "registry.update_area_labels REFUSED area_id=%r — not found / no labels", area_id
        )
        return f"Refused: could not read the current labels of area `{area_id}` (not found?)."

    current = [str(label) for label in entry["labels"]]
    merged = _merge_labels(current, add, remove)
    if merged == current:
        return f"No change: area `{area_id}` already has labels {_format_label_ids(current)}."

    _audit.info(
        "registry.update_area_labels area_id=%r add=%r remove=%r before=%r after=%r",
        area_id,
        add,
        remove,
        current,
        merged,
    )
    try:
        await ws.update_area(area_id, labels=merged)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.update_area_labels FAILED area_id=%r error=%s", area_id, exc)
        return f"Error updating area labels: {exc}"

    return f"Updated labels on area `{area_id}`: {_format_label_ids(merged)}."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_assign_device_area(
    ctx: Context[Any, Any],
    device_id: str | list[str],
    area_id: str,
    dry_run: bool | None = None,
) -> str:
    """Assign a device to an area (or clear it with an empty string).

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    Prefer this over `ha_assign_entity_area` when a device owns several entities —
    they inherit the device's area unless individually overridden. Get `device_id`
    from `ha_get_registry(kind="device")` and `area_id` from `kind="area"`.

    `device_id` may be a list (max 100). With more than one device the call is a
    PREVIEW (each device's current and new area) until re-called with `dry_run=False`.
    """
    gate = _write_gate(ctx, "assign_device_area")
    if gate is not None:
        return gate

    ws = _get_ws(ctx)
    target = _normalize_area_id(area_id)
    if isinstance(device_id, str) and dry_run is True:
        device_id = [device_id]
    if isinstance(device_id, list):
        ids, bad = _as_targets(device_id)
        if bad is not None:
            return f"Error: {bad}"
        if not ids:
            return "Error: provide at least one device id."
        if (size := _batch_size_gate("assign_device_area", len(ids))) is not None:
            return size
        if len(ids) > 1 or dry_run is True:
            return await _run_batch(
                ctx,
                "assign_device_area",
                "device",
                ids,
                lambda t, row: (
                    (row.get("area_id"), target, {"area_id": target})
                    if row.get("area_id") != target
                    else (row.get("area_id"), target, {})
                ),
                dry_run=dry_run is not False,
            )
        device_id = ids[0]
    _audit.info("registry.assign_device_area device_id=%r area_id=%r", device_id, target)
    try:
        device = await ws.update_device_registry(device_id, area_id=target)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.assign_device_area FAILED device_id=%r error=%s", device_id, exc)
        return f"Error assigning device area: {exc}"

    if target is None:
        return f"Cleared the area assignment on device `{device_id}`."
    return f"Assigned device `{device_id}` to area `{device.get('area_id', target)}`."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_rename_device(
    ctx: Context[Any, Any],
    device_id: str | list[dict[str, str]],
    name_by_user: str | None = None,
    dry_run: bool | None = None,
) -> str:
    """Set a device's user-facing name.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    This sets `name_by_user`, an override layered on top of the name the
    integration reported — the original is preserved and the change does not touch
    any entity_id, so nothing breaks.

    Example: device_id="abc123", name_by_user="Living Room Receiver"

    BATCH: pass `device_id` as a list of `{"id": ..., "name": ...}` objects (max 100).
    With more than one item nothing is written until you re-call with `dry_run=False`.
    """
    gate = _write_gate(ctx, "rename_device")
    if gate is not None:
        return gate

    if isinstance(device_id, str) and dry_run is True and name_by_user is not None:
        device_id, name_by_user = [{"id": device_id, "name": name_by_user}], None
    if isinstance(device_id, list):
        if name_by_user is not None:
            return "Error: in a batch, give each item its own `name`; omit `name_by_user`."
        names, bad = _parse_rename_items(device_id)
        if bad is not None:
            return f"Error: {bad}"
        if not names:
            return "Error: provide at least one `{id, name}` item."
        if (size := _batch_size_gate("rename_device", len(names))) is not None:
            return size
        if len(names) > 1 or dry_run is True:
            return await _run_batch(
                ctx,
                "rename_device",
                "device",
                list(names),
                lambda t, row: (
                    row.get("name_by_user"),
                    names[t],
                    {"name_by_user": names[t]} if row.get("name_by_user") != names[t] else {},
                ),
                dry_run=dry_run is not False,
            )
        ((device_id, name_by_user),) = names.items()
    if name_by_user is None:
        return "Error: provide `name_by_user`."

    ws = _get_ws(ctx)
    _audit.info("registry.rename_device device_id=%r name_by_user=%r", device_id, name_by_user)
    try:
        device = await ws.update_device_registry(device_id, name_by_user=name_by_user)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.rename_device FAILED device_id=%r error=%s", device_id, exc)
        return f"Error renaming device: {exc}"

    return f"Renamed device `{device_id}` to **{device.get('name_by_user', name_by_user)}**."


@mcp.tool(annotations=DESTRUCTIVE_ACTION)
async def ha_delete_config_entry(
    ctx: Context[Any, Any],
    entry_id: str,
    confirm: bool = False,
) -> str:
    """Delete a config entry (integration instance) and everything it owns. DESTRUCTIVE.

    DOUBLE-GATED write op: requires `HA_REGISTRY_WRITE_ENABLED` **and**
    `HA_REGISTRY_DESTRUCTIVE_ENABLED`, and is audit-logged. Requires an admin token.

    **Dry-run by default.** Without `confirm=True` this changes nothing — it reports
    exactly which entities and devices would be removed. Read that report, then
    re-call with `confirm=True` to execute.

    This removes the integration instance along with every entity and device it
    owns. It is the tool for de-duplicating an integration that was set up twice;
    get `entry_id` from `ha_list_config_entries` and make sure you have the
    duplicate, not the original.

    Devices shared with another config entry survive the delete and are called out
    separately in the report.
    """
    gate = _write_gate(ctx, "delete_config_entry")
    if gate is not None:
        return gate
    destructive_gate = _destructive_gate(ctx, "delete_config_entry")
    if destructive_gate is not None:
        return destructive_gate

    ws = _get_ws(ctx)

    # Build the impact report BEFORE touching anything — it is both the dry-run
    # output and the "are you deleting the right entry" check for a confirmed run.
    try:
        entries = await ws.list_config_entries()
        entry = next((e for e in entries if e.get("entry_id") == entry_id), None)
        if entry is None:
            return (
                f"Error: no config entry with `entry_id` `{entry_id}`. "
                "Use `ha_list_config_entries` to find the right one."
            )
        entities = [
            e for e in await ws.list_entity_registry() if e.get("config_entry_id") == entry_id
        ]
        devices = [
            d
            for d in await ws.list_device_registry()
            if entry_id in (d.get("config_entries") or [])
        ]
    except HomeAssistantWSError as exc:
        _audit.warning(
            "registry.delete_config_entry FAILED preview entry_id=%r: %s", entry_id, exc
        )
        return f"Error inspecting config entry: {exc}"

    # A device attached to more than one entry is NOT removed — only its link to
    # this entry is. Reporting those separately keeps the blast radius honest.
    doomed = [d for d in devices if len(d.get("config_entries") or []) <= 1]
    shared = [d for d in devices if len(d.get("config_entries") or []) > 1]

    report = [
        f"**{entry.get('title', '—')}** (`{entry.get('domain', '—')}`, `{entry_id}`)",
        "",
        f"- **Entities removed:** {len(entities)}",
        f"- **Devices removed:** {len(doomed)}",
    ]
    if shared:
        report.append(f"- **Devices kept** (shared with another entry): {len(shared)}")
    if entities:
        listed = ", ".join(f"`{e.get('entity_id')}`" for e in entities[:25])
        more = f" … and {len(entities) - 25} more" if len(entities) > 25 else ""
        report.extend(["", f"Entities: {listed}{more}"])
    if doomed:
        names = ", ".join(
            str(d.get("name_by_user") or d.get("name") or d.get("id")) for d in doomed
        )
        report.extend(["", f"Devices: {names}"])

    if not confirm:
        _audit.info(
            "registry.delete_config_entry DRY-RUN entry_id=%r entities=%d devices=%d",
            entry_id,
            len(entities),
            len(doomed),
        )
        return (
            "**DRY RUN — nothing was deleted.**\n\n"
            + "\n".join(report)
            + "\n\nRe-call with `confirm=True` to execute this deletion."
        )

    _audit.info(
        "registry.delete_config_entry EXECUTE entry_id=%r title=%r entities=%d devices=%d",
        entry_id,
        entry.get("title"),
        len(entities),
        len(doomed),
    )
    try:
        # REST, not ws — HA has no WebSocket command for this. See
        # HomeAssistantClient.delete_config_entry for the evidence.
        result = await _get_rest(ctx).delete_config_entry(entry_id)
    except (HomeAssistantWSError, httpx.HTTPError) as exc:
        _audit.warning("registry.delete_config_entry FAILED entry_id=%r error=%s", entry_id, exc)
        return f"Error deleting config entry: {exc}"

    restart_note = (
        "\n\n**Home Assistant requires a restart** to finish removing this integration."
        if result.get("require_restart")
        else ""
    )
    return "Deleted config entry:\n\n" + "\n".join(report) + restart_note


@mcp.tool(annotations=WRITE_ACTION)
async def ha_create_label(
    ctx: Context[Any, Any],
    name: str,
    color: str | None = None,
    icon: str | None = None,
    description: str | None = None,
) -> str:
    """Create a label.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged). Requires
    an admin HA token.

    Returns the new `label_id`, which `ha_update_entity_labels` and
    `ha_update_device_labels` take. Only the fields you pass are sent.

    Example: name="Fridge sensors", color="blue", icon="mdi:fridge"
    """
    gate = _write_gate(ctx, "create_label")
    if gate is not None:
        return gate

    if not name.strip():
        return "Error: `name` must not be empty."

    ws = _get_ws(ctx)
    _audit.info("registry.create_label name=%r", name)
    try:
        label = await ws.create_label(name, color=color, icon=icon, description=description)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.create_label FAILED name=%r error=%s", name, exc)
        return f"Error creating label: {exc}"

    label_id = label.get("label_id")
    if not label_id:
        _audit.warning("registry.create_label FAILED name=%r error=no label_id in reply", name)
        return "Error creating label: Home Assistant's reply carried no `label_id`."
    return f"Created label **{label.get('name', name)}** (`{label_id}`)"


@mcp.tool(annotations=WRITE_ACTION)
async def ha_update_label(
    ctx: Context[Any, Any],
    label_id: str,
    name: str | None = None,
    color: str | None = None,
    icon: str | None = None,
    description: str | None = None,
) -> str:
    """Edit a label's name, colour, icon or description.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged). Requires
    an admin HA token.

    Omitted fields are left unchanged. An empty string for `color`, `icon` or
    `description` clears it; an empty `name` is refused. `label_id` comes from
    `ha_get_registry(kind="label")`. HA refuses a duplicate name.

    Example: label_id="fridge_sensors", name="Fridge", color="blue"
    """
    gate = _write_gate(ctx, "update_label")
    if gate is not None:
        return gate

    if not valid_label_id(label_id):
        return LABEL_ID_ERROR
    if name is not None and not name.strip():
        return "Error: `name` must not be empty."
    if name is None and color is None and icon is None and description is None:
        return "Error: provide at least one of `name`, `color`, `icon`, `description`."

    ws = _get_ws(ctx)
    try:
        current = next(
            (lb for lb in await ws.list_label_registry() if lb.get("label_id") == label_id), None
        )
    except HomeAssistantWSError as exc:
        _audit.warning("registry.update_label FAILED label_id=%r reading: %s", label_id, exc)
        return f"Error reading label registry: {exc}"
    if current is None:
        _audit.warning("registry.update_label REFUSED label_id=%r — unknown label id", label_id)
        return (
            f'Refused: unknown label id `{label_id}`. Use `ha_get_registry(kind="label")` for ids.'
        )

    # Omitted keys never differ; "" clears, so it equals a current None/"".
    wanted = {"name": name, "color": color, "icon": icon, "description": description}
    if all(v is None or v == (current.get(k) or "") for k, v in wanted.items()):
        return f"No change: label `{label_id}` already has those values."

    _audit.info(
        "registry.update_label label_id=%r name=%r color=%r icon=%r description=%r",
        label_id,
        name,
        color,
        icon,
        description,
    )
    try:
        label = await ws.update_label(
            label_id, name=name, color=color, icon=icon, description=description
        )
    except HomeAssistantWSError as exc:
        _audit.warning("registry.update_label FAILED label_id=%r error=%s", label_id, exc)
        return f"Error updating label: {exc}"

    return f"Updated label **{label.get('name', name or label_id)}** (`{label_id}`)"


_PREVIEW_LIMIT = 25


def _format_carriers(title: str, ids: list[str]) -> str:
    listed = ", ".join(f"`{i}`" for i in ids[:_PREVIEW_LIMIT])
    more = f" ... and {len(ids) - _PREVIEW_LIMIT} more" if len(ids) > _PREVIEW_LIMIT else ""
    return f"- **{title}** ({len(ids)}): {listed}{more}" if ids else f"- **{title}:** 0"


@mcp.tool(annotations=DESTRUCTIVE_ACTION)
async def ha_delete_label(
    ctx: Context[Any, Any],
    label_id: str,
    confirm: bool = False,
) -> str:
    """Delete a label. DESTRUCTIVE.

    DOUBLE-GATED write op: requires `HA_REGISTRY_WRITE_ENABLED` **and**
    `HA_REGISTRY_DESTRUCTIVE_ENABLED`, and is audit-logged. Requires an admin token.

    **Dry-run by default.** Without `confirm=True` this changes nothing — it lists
    every entity, device and area carrying the label, plus any automation, script,
    scene or group that references it. Home Assistant strips the label from all of
    them on delete. Re-call with `confirm=True` to execute.

    If the preview cannot be built, nothing is deleted. `label_id` comes from
    `ha_get_registry(kind="label")`.
    """
    gate = _write_gate(ctx, "delete_label")
    if gate is not None:
        return gate
    destructive_gate = _destructive_gate(ctx, "delete_label")
    if destructive_gate is not None:
        return destructive_gate

    if not valid_label_id(label_id):
        return LABEL_ID_ERROR

    ws = _get_ws(ctx)
    try:
        label = next(
            (lb for lb in await ws.list_label_registry() if lb.get("label_id") == label_id), None
        )
        if label is None:
            return (
                f"Error: no label with id `{label_id}`. "
                'Use `ha_get_registry(kind="label")` to find the right one.'
            )
        entities = [
            str(e.get("entity_id"))
            for e in await ws.list_entity_registry()
            if label_id in (e.get("labels") or [])
        ]
        devices = [
            str(d.get("name_by_user") or d.get("name") or d.get("id"))
            for d in await ws.list_device_registry()
            if label_id in (d.get("labels") or [])
        ]
        area_rows = await ws.list_area_registry()
        if any(not isinstance(a.get("labels"), list) for a in area_rows):
            # Unverified against live HA: a missing key would understate the impact.
            _audit.warning(
                "registry.delete_label FAILED preview label_id=%r: no area labels", label_id
            )
            return (
                "Error inspecting label (nothing was deleted): the area registry did not "
                "report `labels`, so the areas carrying it cannot be listed."
            )
        areas = [
            str(a.get("name") or a.get("area_id")) for a in area_rows if label_id in a["labels"]
        ]
        related = await ws.search_related("label", label_id)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.delete_label FAILED preview label_id=%r: %s", label_id, exc)
        return f"Error inspecting label (nothing was deleted): {exc}"

    references = {k: v for k, v in related.items() if k in _REFERENCING_TYPES and v}

    report = [
        f"**{label.get('name', '—')}** (`{label_id}`)",
        "",
        _format_carriers("Entities", entities),
        _format_carriers("Devices", devices),
        _format_carriers("Areas", areas),
    ]
    if references:
        report.extend(["", "Referenced by:", _format_references(references)])

    if not confirm:
        _audit.info(
            "registry.delete_label DRY-RUN label_id=%r entities=%d devices=%d areas=%d refs=%d",
            label_id,
            len(entities),
            len(devices),
            len(areas),
            sum(len(v) for v in references.values()),
        )
        return (
            "**DRY RUN — nothing was deleted.**\n\n"
            + "\n".join(report)
            + "\n\nDeleting strips this label from everything above. "
            "Re-call with `confirm=True` to execute this deletion."
        )

    _audit.info(
        "registry.delete_label EXECUTE label_id=%r name=%r entities=%d devices=%d areas=%d",
        label_id,
        label.get("name"),
        len(entities),
        len(devices),
        len(areas),
    )
    try:
        await ws.delete_label(label_id)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.delete_label FAILED label_id=%r error=%s", label_id, exc)
        return f"Error deleting label: {exc}"

    return "Deleted label:\n\n" + "\n".join(report)


async def _batch_labels(
    ctx: Context[Any, Any],
    op: str,
    kind: str,
    ids: list[str],
    add: list[str],
    remove: list[str],
    dry_run: bool,
) -> str:
    """Batch of `_update_labels`: merge per target, never send a bare list."""
    try:
        known = {
            str(lb["label_id"])
            for lb in await _get_ws(ctx).list_label_registry()
            if lb.get("label_id")
        }
    except Exception as exc:
        _audit.warning("registry.%s FAILED reading label registry: %s", op, exc)
        _audit_summary(op, len(ids), 0, 0, dry_run, "FAILED reading label registry")
        return f"Error reading label registry: {exc}"
    unknown = [a for a in dict.fromkeys([*add, *remove]) if a not in known]
    problems = [f"unknown label id(s) {', '.join(f'`{u}`' for u in unknown)}"] if unknown else []

    def plan(target: str, row: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]] | None:
        if not isinstance(row.get("labels"), list):
            return None
        current = [str(label) for label in row["labels"]]
        merged = _merge_labels(current, add, remove)
        return current, merged, {} if merged == current else {"labels": merged}

    return await _run_batch(ctx, op, kind, ids, plan, dry_run=dry_run, problems=problems)


async def _update_labels(
    ctx: Context[Any, Any],
    kind: str,
    target_id: str | list[str],
    add: list[str] | None,
    remove: list[str] | None,
    dry_run: bool | None = None,
) -> str:
    """Shared read-merge-send for entity and device labels.

    HA's `labels` is a FULL-REPLACEMENT list, so a bare `labels=[new]` would wipe the
    existing ones. Every step fails closed: nothing is written unless the target was
    found, its current labels were read, and every added id exists.
    """
    op = f"update_{kind}_labels"
    gate = _write_gate(ctx, op)
    if gate is not None:
        return gate

    add = [a.strip() for a in add or [] if a.strip()]
    remove = [r.strip() for r in remove or [] if r.strip()]
    if not add and not remove:
        return "Error: provide at least one label id in `add` or `remove`."

    ws = _get_ws(ctx)
    if isinstance(target_id, str) and dry_run is True:
        target_id = [target_id]
    if isinstance(target_id, list):
        ids, bad = _as_targets(target_id)
        if bad is not None:
            return f"Error: {bad}"
        if not ids:
            return f"Error: provide at least one {kind} id."
        if (size := _batch_size_gate(op, len(ids))) is not None:
            return size
        if len(ids) > 1 or dry_run is True:
            return await _batch_labels(ctx, op, kind, ids, add, remove, dry_run is not False)
        target_id = ids[0]
    try:
        known = {
            str(lb["label_id"]) for lb in await ws.list_label_registry() if lb.get("label_id")
        }
        unknown = [a for a in add if a not in known]
        if unknown:
            _audit.warning(
                "registry.%s REFUSED %s=%r — unknown label id(s) %r", op, kind, target_id, unknown
            )
            return (
                f"Refused: unknown label id(s) {', '.join(f'`{u}`' for u in unknown)}. "
                'Use `ha_get_registry(kind="label")` for ids, or `ha_create_label`.'
            )
        if kind == "entity":
            entry = await ws.get_entity_registry_entry(target_id)
        else:
            entry = next(
                (d for d in await ws.list_device_registry() if d.get("id") == target_id), {}
            )
    except HomeAssistantWSError as exc:
        _audit.warning("registry.%s FAILED %s=%r reading: %s", op, kind, target_id, exc)
        return f"Error reading {kind} labels: {exc}"

    if not entry or not isinstance(entry.get("labels"), list):
        _audit.warning("registry.%s REFUSED %s=%r — not found / no labels", op, kind, target_id)
        return f"Refused: could not read the current labels of {kind} `{target_id}` (not found?)."

    current = [str(label) for label in entry["labels"]]
    merged = _merge_labels(current, add, remove)
    if merged == current:
        return f"No change: {kind} `{target_id}` already has labels {_format_label_ids(current)}."

    _audit.info(
        "registry.%s %s=%r add=%r remove=%r before=%r after=%r",
        op,
        kind,
        target_id,
        add,
        remove,
        current,
        merged,
    )
    try:
        if kind == "entity":
            await ws.update_entity_registry(target_id, labels=merged)
        else:
            await ws.update_device_registry(target_id, labels=merged)
    except HomeAssistantWSError as exc:
        _audit.warning("registry.%s FAILED %s=%r error=%s", op, kind, target_id, exc)
        return f"Error updating {kind} labels: {exc}"

    return f"Updated labels on {kind} `{target_id}`: {_format_label_ids(merged)}."


@mcp.tool(annotations=WRITE_ACTION)
async def ha_update_entity_labels(
    ctx: Context[Any, Any],
    entity_id: str | list[str],
    add: list[str] | None = None,
    remove: list[str] | None = None,
    dry_run: bool | None = None,
) -> str:
    """Add and/or remove labels on an entity.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    HA replaces the whole `labels` list on update, so this tool reads the current
    labels, computes current + add - remove (deduped, order kept) and sends the full
    merged list. Takes `label_id`s (see `ha_get_registry(kind="label")`), not names.
    Refuses on an unknown label id or an entity it cannot read; skips the write when
    nothing would change.

    `entity_id` may be a list (max 100); each target is merged separately. With more
    than one entity the call is a PREVIEW (before/after labels per entity) until
    re-called with `dry_run=False`.
    """
    return await _update_labels(ctx, "entity", entity_id, add, remove, dry_run)


@mcp.tool(annotations=WRITE_ACTION)
async def ha_update_device_labels(
    ctx: Context[Any, Any],
    device_id: str | list[str],
    add: list[str] | None = None,
    remove: list[str] | None = None,
    dry_run: bool | None = None,
) -> str:
    """Add and/or remove labels on a device.

    GATED write op (requires `HA_REGISTRY_WRITE_ENABLED`, audit-logged).

    Same read-merge-send behaviour as `ha_update_entity_labels`: HA replaces the
    whole `labels` list, so the merged list is sent. Get `device_id` from
    `ha_get_registry(kind="device")`. `device_id` may be a list (max 100) and then
    previews until re-called with `dry_run=False`.
    """
    return await _update_labels(ctx, "device", device_id, add, remove, dry_run)
