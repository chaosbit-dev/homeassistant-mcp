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

_NONE: frozenset[str] = frozenset()
_ON_OFF = {"turn_on": _NONE, "turn_off": _NONE, "toggle": _NONE}
_LIGHT = frozenset(
    {"brightness", "brightness_pct", "brightness_step", "brightness_step_pct", "transition"}
    | {"color_temp_kelvin", "color_name", "rgb_color", "hs_color", "xy_color", "effect", "flash"}
)

# What a household caller may call: domain -> service -> the data keys it may carry besides
# `entity_id`. Keys are listed because some of them carry power of their own: `variables` on
# a script or automation overrides its own variables, and with them its conditions and even
# which service it calls.
#
# `automation` has only `trigger`: turning an automation off is silent until someone notices.
# `scene` has only `turn_on`: `scene.apply` and `scene.create` take arbitrary entity states.
HOUSEHOLD_SERVICES: dict[str, dict[str, frozenset[str]]] = {
    "automation": {"trigger": frozenset({"skip_condition"})},
    "button": {"press": _NONE},
    "climate": {
        "set_temperature": frozenset(
            {"temperature", "target_temp_high", "target_temp_low", "hvac_mode"}
        ),
        "set_hvac_mode": frozenset({"hvac_mode"}),
        "set_preset_mode": frozenset({"preset_mode"}),
        "set_fan_mode": frozenset({"fan_mode"}),
        "turn_on": _NONE,
        "turn_off": _NONE,
    },
    "cover": {
        "open_cover": _NONE,
        "close_cover": _NONE,
        "stop_cover": _NONE,
        "toggle": _NONE,
        "set_cover_position": frozenset({"position"}),
    },
    "fan": {
        **_ON_OFF,
        "turn_on": frozenset({"percentage", "preset_mode"}),
        "set_percentage": frozenset({"percentage"}),
        "set_preset_mode": frozenset({"preset_mode"}),
        "oscillate": frozenset({"oscillating"}),
        "set_direction": frozenset({"direction"}),
    },
    "input_button": {"press": _NONE},
    "light": {"turn_on": _LIGHT, "toggle": _LIGHT, "turn_off": frozenset({"transition"})},
    "media_player": {
        **_ON_OFF,
        "volume_set": frozenset({"volume_level"}),
        "volume_up": _NONE,
        "volume_down": _NONE,
        "volume_mute": frozenset({"is_volume_muted"}),
        "media_play": _NONE,
        "media_pause": _NONE,
        "media_stop": _NONE,
        "media_play_pause": _NONE,
        "media_next_track": _NONE,
        "media_previous_track": _NONE,
        "select_source": frozenset({"source"}),
        "select_sound_mode": frozenset({"sound_mode"}),
        "play_media": frozenset({"media_content_id", "media_content_type", "enqueue", "announce"}),
    },
    "scene": {"turn_on": frozenset({"transition"})},
    "script": {"turn_on": _NONE, "turn_off": _NONE},
    "switch": _ON_OFF,
    "vacuum": {
        "start": _NONE,
        "pause": _NONE,
        "stop": _NONE,
        "return_to_base": _NONE,
        "locate": _NONE,
    },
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
    allowed_keys = HOUSEHOLD_SERVICES.get(domain, {}).get(service)
    if allowed_keys is None:
        raise CallRefusedError("Your account can't call that service through this connector.")
    groups = [key for key in (*GROUP_KEYS, "target") if key in data]
    if groups:
        # Resolving a group needs an admin token, and it could hold a denied entity.
        raise CallRefusedError(
            f"Target exact entity ids instead of {', '.join(groups)}; "
            "ha_get_area_summary lists the entities in an area."
        )
    if data.keys() - allowed_keys - {"entity_id"}:
        # The rejected names are the caller's text, so they are not echoed or logged.
        listed = ", ".join(sorted(allowed_keys)) or "no extra data"
        raise CallRefusedError(f"For your account, {domain}.{service} accepts {listed}.")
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

    def check_call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        check_service(domain, service, data, self._deny)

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
