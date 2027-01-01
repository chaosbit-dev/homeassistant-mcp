"""What a `household` caller may do, and the client that enforces it.

Home Assistant refuses a non-admin token on registry, person and integration writes, but it
does not check permissions on most service calls. The limits here cover that gap. They sit
in `HouseholdClient.call_service`, the one place every tool's service call goes through, so
a tool cannot skip them.
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, NoReturn

from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.targets import GROUP_KEYS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant_mcp.config import Settings
    from homeassistant_mcp.ha_ws import HomeAssistantWebSocketClient
    from homeassistant_mcp.identity import Identity

# The tools a household caller sees and may call. A new tool is owner-only until listed here.
HOUSEHOLD_TOOLS = frozenset(
    {
        "ha_activate_scene",
        "ha_call_service",
        "ha_get_area_summary",
        "ha_get_camera_snapshot",
        "ha_get_entity_state",
        "ha_get_history",
        "ha_get_logbook",
        "ha_list_areas",
        "ha_list_automations",
        "ha_list_entities",
        "ha_list_scenes",
        "ha_media_player_control",
        "ha_search_entities",
        "ha_set_climate",
        "ha_set_light",
        "ha_toggle",
        "ha_trigger_automation",
    }
)

_ON_OFF = frozenset({"turn_on", "turn_off", "toggle"})

# Services a household caller may call, by domain. `automation` has only `trigger`: turning
# an automation off is silent until someone notices. `scene` has only `turn_on`:
# `scene.apply` and `scene.create` take arbitrary entity states.
HOUSEHOLD_SERVICES: dict[str, frozenset[str]] = {
    "automation": frozenset({"trigger"}),
    "button": frozenset({"press"}),
    "climate": frozenset(
        {"set_temperature", "set_hvac_mode", "set_preset_mode", "set_fan_mode"}
        | {"turn_on", "turn_off"}
    ),
    "cover": frozenset(
        {"open_cover", "close_cover", "stop_cover", "toggle", "set_cover_position"}
    ),
    "fan": _ON_OFF | {"set_percentage", "set_preset_mode", "oscillate", "set_direction"},
    "input_button": frozenset({"press"}),
    "light": _ON_OFF,
    "media_player": _ON_OFF
    | {"volume_set", "volume_up", "volume_down", "volume_mute"}
    | {"media_play", "media_pause", "media_stop", "media_play_pause"}
    | {"media_next_track", "media_previous_track"}
    | {"select_source", "select_sound_mode", "play_media"},
    "scene": frozenset({"turn_on"}),
    "script": frozenset({"turn_on", "turn_off"}),
    "switch": _ON_OFF,
    "vacuum": frozenset({"start", "pause", "stop", "return_to_base", "locate"}),
}

_ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


class CallRefusedError(Exception):
    """The caller's role does not allow this. The message is safe to show the caller."""


def _entity_ids(value: Any) -> list[str]:
    """Explicit entity ids, lower-cased as HA does. Refuses `all`, blanks and anything odd."""
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, list | tuple) or not items:
        raise CallRefusedError("Name the entities to control in entity_id.")
    ids = [item.strip().lower() if isinstance(item, str) else "" for item in items]
    if not all(_ENTITY_ID.fullmatch(i) for i in ids):
        raise CallRefusedError("entity_id must list exact entity ids, not `all` or a group.")
    return ids


def check_service(
    domain: str, service: str, data: dict[str, Any], deny: Iterable[str]
) -> dict[str, Any]:
    """Return the service data to send, or raise CallRefusedError."""
    if service not in HOUSEHOLD_SERVICES.get(domain, frozenset()):
        raise CallRefusedError("Your account can't call that service through this connector.")
    groups = [key for key in (*GROUP_KEYS, "target") if key in data]
    if groups:
        # Resolving a group needs an admin token, and it could hold a denied entity.
        raise CallRefusedError(
            f"Target exact entity ids instead of {', '.join(groups)}; "
            "ha_get_area_summary lists the entities in an area."
        )
    ids = _entity_ids(data.get("entity_id"))
    patterns = tuple(deny)
    for eid in ids:
        if eid.split(".", 1)[0] != domain:
            raise CallRefusedError(f"`{eid}` is not a {domain} entity.")
        if any(fnmatchcase(eid, pattern) for pattern in patterns):
            raise CallRefusedError(f"Your account can't control `{eid}` through this connector.")
    if domain == "automation" and data.get("skip_condition") is not False:
        # HA skips the automation's own conditions unless told not to.
        raise CallRefusedError("Run automations with skip_condition set to false.")
    return {**data, "entity_id": ids}


class HouseholdClient(HomeAssistantClient):
    """REST client for a non-admin person: limited service calls, no template API.

    HA's template API needs an admin token, so areas and labels are read from the registry
    lists instead, which any user may read.
    """

    def __init__(
        self, settings: Settings, identity: Identity, ws: HomeAssistantWebSocketClient
    ) -> None:
        super().__init__(settings, token=identity.token)
        self._ws = ws
        self._deny = identity.deny_entities

    async def call_service(
        self, domain: str, service: str, data: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        checked = check_service(domain, service, data or {}, self._deny)
        return await super().call_service(domain, service, checked)

    async def render_template(self, template: str) -> NoReturn:
        raise CallRefusedError("Templates need an admin account.")

    async def delete_config_entry(self, entry_id: str) -> NoReturn:
        raise CallRefusedError("Deleting an integration needs an admin account.")

    async def get_areas(self) -> list[dict[str, Any]]:
        """Same answer as HA's `area_entities`: own area first, else the device's area."""
        areas = await self._ws.list_area_registry()
        devices = await self._ws.list_device_registry()
        device_area = {d.get("id"): d.get("area_id") for d in devices}
        members: dict[str, list[str]] = {}
        for entry in await self._ws.list_entity_registry():
            area_id = entry.get("area_id")
            if area_id is None and entry.get("disabled_by") is None:
                area_id = device_area.get(entry.get("device_id"))
            if area_id is not None:
                members.setdefault(area_id, []).append(str(entry["entity_id"]))
        return [
            {
                "area_id": a["area_id"],
                "name": a["name"],
                "entities": members.get(a["area_id"], []),
            }
            for a in areas
        ]

    async def label_entities(self, label: str) -> set[str]:
        entries = await self._ws.list_entity_registry()
        return {str(e["entity_id"]) for e in entries if label in (e.get("labels") or [])}
