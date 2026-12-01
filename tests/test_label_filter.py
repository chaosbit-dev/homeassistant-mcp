"""Tests for querying entities and devices by label."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.config import Settings
from homeassistant_mcp.tools.entities import ha_list_entities
from homeassistant_mcp.tools.registry import ha_get_registry
from tests.conftest import SAMPLE_STATES
from tests.test_registry import FakeWS, _FakeContext, _settings


class _LabelRows(FakeWS):
    async def list_entity_registry(self) -> list[dict[str, Any]]:
        return [
            {"entity_id": "light.kitchen", "labels": ["holiday", "x"]},
            {"entity_id": "light.hall", "labels": ["other"]},
            {"entity_id": "light.bare"},
        ]

    async def list_device_registry(self) -> list[dict[str, Any]]:
        return [
            {"id": "dev1", "name": "Tree", "labels": ["holiday"]},
            {"id": "dev2", "name": "Lamp", "labels": []},
        ]


def _ctx() -> _FakeContext:
    return _FakeContext(_LabelRows(), _settings())


class TestRegistryLabel:
    async def test_entity_rows_filtered(self) -> None:
        result = await ha_get_registry(_ctx(), kind="entity", label="holiday")
        assert "light.kitchen" in result
        assert "light.hall" not in result and "light.bare" not in result
        assert "(1)" in result

    async def test_device_rows_filtered(self) -> None:
        result = await ha_get_registry(_ctx(), kind="device", label="holiday")
        assert "Tree" in result and "Lamp" not in result

    async def test_composes_with_search_and_counts_after_filter(self) -> None:
        result = await ha_get_registry(_ctx(), kind="entity", label="holiday", limit=1)
        assert "Showing" not in result
        none = await ha_get_registry(_ctx(), kind="entity", label="holiday", search="hall")
        assert none.startswith("No entity registry entries")

    @pytest.mark.parametrize("kind", ["area", "label"])
    async def test_refused_for_other_kinds(self, kind: str) -> None:
        result = await ha_get_registry(_ctx(), kind=kind, label="holiday")
        assert result == "Error: `label` filters entity and device rows only."

    async def test_unknown_id_hints_at_label_kind(self) -> None:
        result = await ha_get_registry(_ctx(), kind="entity", label="nope")
        assert result.startswith("No entity registry entries")
        assert 'kind="label"' in result

    async def test_hostile_id_refused(self) -> None:
        result = await ha_get_registry(_ctx(), kind="entity", label="x') }}{{ 7*7 }}")
        assert result.startswith("Error: `label` must be a label_id")

    async def test_no_label_output_unchanged(self) -> None:
        result = await ha_get_registry(_ctx(), kind="entity")
        assert "light.kitchen" in result and "light.hall" in result and "light.bare" in result


class _HA:
    """Context carrying a real client, with respx mocking /api/template."""

    def __init__(self, client: HomeAssistantClient) -> None:
        self.request_context = type("_Req", (), {"lifespan_context": {"ha": client}})()


def _template_handler(request: httpx.Request) -> httpx.Response:
    template = json.loads(request.content)["template"]
    if "label_entities" in template:
        return httpx.Response(200, text=json.dumps(["light.kitchen", "switch.porch_light"]))
    return httpx.Response(
        200,
        text=json.dumps(
            [
                {
                    "area_id": "k",
                    "name": "Kitchen",
                    "entities": ["light.kitchen", "light.living_room"],
                }
            ]
        ),
    )


async def _client() -> HomeAssistantClient:
    client = HomeAssistantClient(Settings(url="http://ha.test:8123", token="t"))
    await client.start()
    return client


@respx.mock
async def test_list_entities_label_intersects_states() -> None:
    respx.get("http://ha.test:8123/api/states").mock(
        return_value=httpx.Response(200, json=SAMPLE_STATES)
    )
    route = respx.post("http://ha.test:8123/api/template").mock(side_effect=_template_handler)
    ctx: Any = _HA(await _client())
    result = await ha_list_entities(ctx, label="holiday")
    assert "light.kitchen" in result and "switch.porch_light" in result
    assert "light.living_room" not in result
    sent = [json.loads(c.request.content)["template"] for c in route.calls]
    assert "{{ label_entities('holiday') | tojson }}" in sent


@respx.mock
async def test_list_entities_label_composes_with_domain() -> None:
    respx.get("http://ha.test:8123/api/states").mock(
        return_value=httpx.Response(200, json=SAMPLE_STATES)
    )
    respx.post("http://ha.test:8123/api/template").mock(side_effect=_template_handler)
    ctx: Any = _HA(await _client())
    result = await ha_list_entities(ctx, domain="switch", label="holiday")
    assert "switch.porch_light" in result and "light.kitchen" not in result


@respx.mock
async def test_list_entities_hostile_label_refused_without_request() -> None:
    states = respx.get("http://ha.test:8123/api/states").mock(
        return_value=httpx.Response(200, json=SAMPLE_STATES)
    )
    template = respx.post("http://ha.test:8123/api/template").mock(side_effect=_template_handler)
    ctx: Any = _HA(await _client())
    result = await ha_list_entities(ctx, label="x') }}{{ 7*7 }}")
    assert result.startswith("Error: `label` must be a label_id")
    assert not states.called and not template.called


@respx.mock
async def test_list_entities_without_label_makes_no_label_call() -> None:
    respx.get("http://ha.test:8123/api/states").mock(
        return_value=httpx.Response(200, json=SAMPLE_STATES)
    )
    route = respx.post("http://ha.test:8123/api/template").mock(side_effect=_template_handler)
    ctx: Any = _HA(await _client())
    await ha_list_entities(ctx)
    assert all("label_entities" not in c.request.content.decode() for c in route.calls)
