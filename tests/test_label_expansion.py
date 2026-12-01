"""Label targets resolve the way HA expands them: labelled entities, devices and areas.

The resolution template is rendered here by a sandboxed Jinja environment over a fake
registry with HA's helper semantics, so these tests check what the template computes,
not just what it says.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
import respx
from jinja2.sandbox import ImmutableSandboxedEnvironment

from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.config import Settings
from homeassistant_mcp.targets import TargetError, build_template, resolve_targets
from homeassistant_mcp.tools.services import ha_call_service

BASE = "http://ha.test:8123/api"

# entity -> (device, own area, labels)
ENTITIES: dict[str, tuple[str | None, str | None, set[str]]] = {
    "light.desk": (None, None, {"night"}),  # labelled directly
    "light.lamp": ("d1", None, set()),  # on the labelled device d1
    "sensor.lamp_power": ("d1", None, set()),  # on d1 too
    # On d1 but with its own area: HA skips it when d1 is reached through a label, so the
    # preview includes it deliberately (a superset, never an undercount).
    "light.lamp_shelf": ("d1", "attic", set()),
    "light.porch": (None, "porch", set()),  # in the labelled area
    "switch.porch_heater": ("d2", None, set()),  # device d2 sits in the labelled area
    "light.attic": (None, "attic", set()),  # unrelated
}
DEVICES: dict[str, tuple[str | None, set[str]]] = {
    "d1": (None, {"night"}),
    "d2": ("porch", set()),
}
AREAS: dict[str, set[str]] = {"porch": {"outside"}, "attic": set()}


def _device_entities(device_id: str) -> list[str]:
    return [e for e, (d, _, _) in ENTITIES.items() if d == device_id]


def _area_entities(area_id: str) -> list[str]:
    # HA: entities in the area, plus entities of devices in the area with no own area.
    out = [e for e, (_, a, _) in ENTITIES.items() if a == area_id]
    for dev, (dev_area, _) in DEVICES.items():
        if dev_area == area_id:
            out += [e for e in _device_entities(dev) if ENTITIES[e][1] is None]
    return out


def _render(template: str) -> str:
    env = ImmutableSandboxedEnvironment()
    env.filters["to_json"] = json.dumps
    env.globals.update(
        label_entities=lambda lb: [e for e, (_, _, ls) in ENTITIES.items() if lb in ls],
        label_devices=lambda lb: [d for d, (_, ls) in DEVICES.items() if lb in ls],
        label_areas=lambda lb: [a for a, ls in AREAS.items() if lb in ls],
        device_entities=_device_entities,
        area_entities=_area_entities,
        floor_entities=lambda f: [],
    )
    return env.from_string(template).render()


class _FakeHA:
    def __init__(self, render: Any = _render) -> None:
        self.render = render
        self.templates: list[str] = []

    async def render_template(self, template: str) -> str:
        self.templates.append(template)
        return str(self.render(template))


async def _resolve(data: dict[str, Any], ha: _FakeHA | None = None) -> list[str]:
    return await resolve_targets(ha or _FakeHA(), data)  # type: ignore[arg-type]


async def test_label_on_entity_resolves_the_entity() -> None:
    assert "light.desk" in await _resolve({"label_id": "night"})


async def test_label_on_device_resolves_the_devices_entities() -> None:
    resolved = await _resolve({"label_id": "night"})
    assert {"light.lamp", "sensor.lamp_power"} <= set(resolved)


async def test_device_entity_with_its_own_area_is_kept_as_a_superset() -> None:
    assert "light.lamp_shelf" in await _resolve({"label_id": "night"})


async def test_label_on_area_resolves_the_areas_entities_and_devices() -> None:
    resolved = await _resolve({"label_id": "outside"})
    assert resolved == ["light.porch", "switch.porch_heater"]


async def test_label_matching_nothing_resolves_empty() -> None:
    assert await _resolve({"label_id": "nowhere"}) == []


async def test_labels_and_other_groups_union_without_duplicates() -> None:
    resolved = await _resolve(
        {"entity_id": "light.desk", "label_id": ["night", "outside"], "area_id": "porch"}
    )
    assert resolved == [
        "light.desk",
        "light.lamp",
        "sensor.lamp_power",
        "light.lamp_shelf",
        "light.porch",
        "switch.porch_heater",
    ]


def test_non_label_groups_use_their_helper_only() -> None:
    tmpl = build_template({"area_id": ["kitchen"], "device_id": ["abc123"]})
    assert "area_entities('kitchen')" in tmpl
    assert "device_entities('abc123')" in tmpl
    assert "label_devices" not in tmpl


async def test_non_list_render_fails_closed() -> None:
    with pytest.raises(TargetError, match="TypeError"):
        await _resolve({"label_id": "night"}, _FakeHA(lambda t: '"light.desk"'))


@respx.mock
async def test_audit_count_includes_device_and_area_entities(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End to end: the preview and resolved=N cover everything HA would act on."""
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    ha = HomeAssistantClient(Settings(url="http://ha.test:8123", token="t"))
    await ha.start()
    ctx = type(
        "_Ctx", (), {"request_context": type("_Req", (), {"lifespan_context": {"ha": ha}})()}
    )()

    def _template(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_render(json.loads(request.content)["template"]))

    respx.post(f"{BASE}/template").mock(side_effect=_template)
    try:
        out = await ha_call_service(
            ctx, "homeassistant", "turn_off", data={"label_id": "night"}, dry_run=True
        )
    finally:
        await ha.stop()
    assert "Targets resolved (4)" in out
    assert "`sensor.lamp_power`" in out
    msgs = [r.getMessage() for r in caplog.records if r.name == "homeassistant_mcp.audit"]
    assert len(msgs) == 1
    assert "resolved=4" in msgs[0]
