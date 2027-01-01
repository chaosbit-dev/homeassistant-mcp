"""What a household caller may control, and how areas work without the template API."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from homeassistant_mcp.config import Settings
from homeassistant_mcp.household import (
    HOUSEHOLD_SERVICES,
    CallRefusedError,
    HouseholdClient,
    check_service,
)
from homeassistant_mcp.identity import Identity

DENY = ("button.router_*", "switch.modem")


@pytest.mark.parametrize(
    ("domain", "service", "data"),
    [
        ("light", "turn_on", {"entity_id": "light.a", "brightness_pct": 5}),
        ("cover", "open_cover", {"entity_id": ["cover.a", "cover.b"]}),
        ("script", "turn_on", {"entity_id": "script.movie"}),
        ("button", "press", {"entity_id": "button.projector"}),
        ("automation", "trigger", {"entity_id": "automation.a", "skip_condition": False}),
    ],
)
def test_allowed(domain: str, service: str, data: dict[str, Any]) -> None:
    assert check_service(domain, service, data, DENY)["entity_id"]


@pytest.mark.parametrize(
    ("domain", "service", "data"),
    [
        # Services outside the list, including raw ones that skip guards inside scripts.
        ("rest_command", "anything", {}),
        ("shell_command", "anything", {}),
        ("homeassistant", "turn_off", {"entity_id": "automation.a"}),
        ("homeassistant", "restart", {}),
        ("script", "movie", {}),
        ("scene", "apply", {"entities": {"switch.modem": "off"}}),
        ("automation", "turn_off", {"entity_id": "automation.a"}),
        ("automation", "toggle", {"entity_id": "automation.a"}),
        ("light/../automation", "turn_off", {"entity_id": "automation.a"}),
        # Running an automation past its own conditions, which is HA's default.
        ("automation", "trigger", {"entity_id": "automation.a"}),
        ("automation", "trigger", {"entity_id": "automation.a", "skip_condition": True}),
        ("automation", "trigger", {"entity_id": "automation.a", "skip_condition": 0}),
        # Caller variables override the script's or automation's own.
        ("script", "turn_on", {"entity_id": "script.a", "variables": {"service": "x.y"}}),
        (
            "automation",
            "trigger",
            {"entity_id": "automation.a", "skip_condition": False, "variables": {"safe": True}},
        ),
        ("light", "turn_on", {"entity_id": "light.a", "unlisted": 1}),
        # Targets that hide what is controlled.
        ("switch", "turn_off", {}),
        ("switch", "turn_off", {"entity_id": []}),
        ("switch", "turn_off", {"entity_id": "all"}),
        ("switch", "turn_off", {"entity_id": "switch.a, ALL"}),
        ("switch", "turn_off", {"entity_id": {"x": 1}}),
        ("switch", "turn_off", {"entity_id": "0123456789abcdef0123456789abcdef"}),
        ("switch", "turn_off", {"entity_id": "switch.a", "area_id": "den"}),
        ("switch", "turn_off", {"entity_id": "switch.a", "label_id": []}),
        ("switch", "turn_off", {"entity_id": "switch.a", "target": {}}),
        ("switch", "turn_off", {"entity_id": "light.a"}),
        # Denied entities, however they are written.
        ("button", "press", {"entity_id": "button.router_reboot"}),
        ("switch", "turn_off", {"entity_id": "switch.a,SWITCH.Modem"}),
        ("switch", "turn_off", {"entity_id": ["switch.a", " switch.modem "]}),
    ],
)
def test_refused(domain: str, service: str, data: dict[str, Any]) -> None:
    with pytest.raises(CallRefusedError):
        check_service(domain, service, data, DENY)


def test_no_service_lets_variables_through() -> None:
    keys = [k for services in HOUSEHOLD_SERVICES.values() for k in services.values()]
    assert not any("variables" in k for k in keys)


def test_automations_can_only_be_run() -> None:
    assert set(HOUSEHOLD_SERVICES["automation"]) == {"trigger"}
    assert "homeassistant" not in HOUSEHOLD_SERVICES


class FakeWS:
    async def list_area_registry(self) -> list[dict[str, Any]]:
        return [{"area_id": "den", "name": "Den"}, {"area_id": "attic", "name": "Attic"}]

    async def list_device_registry(self) -> list[dict[str, Any]]:
        return [{"id": "d1", "area_id": "den"}, {"id": "d2", "area_id": None}]

    async def list_entity_registry(self) -> list[dict[str, Any]]:
        def entry(eid: str, area: str | None, device: str | None, **kw: Any) -> dict[str, Any]:
            return {"entity_id": eid, "area_id": area, "device_id": device, **kw}

        return [
            entry("light.own_area", "den", None, labels=["holiday"]),
            entry("light.from_device", None, "d1"),
            entry("light.overrides_device", "attic", "d1"),
            entry("light.disabled", None, "d1", disabled_by="user"),
            entry("light.nowhere", None, "d2"),
            entry("light.no_device", None, None),
        ]


@pytest.fixture
def client() -> HouseholdClient:
    settings = Settings(url="http://ha.test:8123", token="owner-token")
    me = Identity(name="b", role="household", token="b-token", ws_token="b-token")
    return HouseholdClient(settings, me, FakeWS())  # type: ignore[arg-type]


async def test_areas_and_labels_come_from_the_registry(client: HouseholdClient) -> None:
    areas = {a["name"]: a["entities"] for a in await client.get_areas()}
    assert areas == {
        "Den": ["light.own_area", "light.from_device"],
        "Attic": ["light.overrides_device"],
    }
    assert await client.label_entities("holiday") == {"light.own_area"}


async def test_call_goes_out_with_the_callers_token(client: HouseholdClient) -> None:
    await client.start()
    with respx.mock:
        route = respx.post("http://ha.test:8123/api/services/light/turn_on").mock(
            return_value=httpx.Response(200, json=[])
        )
        await client.call_service("light", "turn_on", {"entity_id": "Light.A"})
        with pytest.raises(CallRefusedError):
            await client.call_service("rest_command", "x")
        assert route.call_count == len(respx.calls) == 1
        request = route.calls[0].request
        assert request.headers["authorization"] == "Bearer b-token"
        assert json.loads(request.content) == {"entity_id": ["light.a"]}
    await client.stop()


async def test_admin_only_rest_paths_are_closed(client: HouseholdClient) -> None:
    with pytest.raises(CallRefusedError):
        await client.render_template("{{ 1 }}")
    with pytest.raises(CallRefusedError):
        await client.delete_config_entry("x")
