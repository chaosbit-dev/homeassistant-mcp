"""Tests for group-target resolution, dry-run and audit lines on service tools."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
import respx

from homeassistant_mcp.client import HomeAssistantClient
from homeassistant_mcp.config import Settings
from homeassistant_mcp.tools.automations import ha_set_automation, ha_trigger_automation
from homeassistant_mcp.tools.services import ha_call_service, ha_toggle

BASE = "http://ha.test:8123/api"


class _FakeContext:
    def __init__(self, ha: HomeAssistantClient) -> None:
        self.request_context = type("_Req", (), {"lifespan_context": {"ha": ha}})()


@pytest.fixture
async def ctx() -> Any:
    c = HomeAssistantClient(Settings(url="http://ha.test:8123", token="t"))
    await c.start()
    return _FakeContext(c)


def _audit_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "homeassistant_mcp.audit"]


@respx.mock
async def test_label_target_resolved_and_listed(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    tmpl = respx.post(f"{BASE}/template").mock(
        return_value=httpx.Response(200, text='["light.a", "light.b"]')
    )
    svc = respx.post(f"{BASE}/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[{"entity_id": "light.a", "state": "off"}])
    )
    out = await ha_call_service(
        ctx, "light", "turn_off", data={"label_id": "night", "secret": "tts-message"}
    )
    assert "Targets resolved (2): `light.a`, `light.b`" in out
    assert "(`light.a`): off" in out
    assert "label_entities('night')" in json.loads(tmpl.calls[0].request.content)["template"]
    assert svc.called
    records = _audit_records(caplog)
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "ha_call_service 'light.turn_off'" in msg
    assert "resolved=2" in msg
    assert "tts-message" not in msg


@respx.mock
async def test_dry_run_makes_no_service_request(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/template").mock(return_value=httpx.Response(200, text='["light.a"]'))
    svc = respx.post(f"{BASE}/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[])
    )
    out = await ha_call_service(
        ctx, "light", "turn_off", entity_id="light.z", data={"area_id": "kitchen"}, dry_run=True
    )
    assert not svc.called
    assert "NOT called" in out
    assert "`light.z`" in out
    assert "`light.a`" in out
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert "dry_run=True" in recs[0].getMessage()
    assert "resolved=2" in recs[0].getMessage()


@respx.mock
async def test_dry_run_fails_closed_real_call_degrades(ctx: Any) -> None:
    respx.post(f"{BASE}/template").mock(return_value=httpx.Response(500))
    svc = respx.post(f"{BASE}/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[])
    )
    out = await ha_call_service(ctx, "light", "turn_off", data={"area_id": "k"}, dry_run=True)
    assert out.startswith("Error:")
    assert not svc.called
    out = await ha_call_service(ctx, "light", "turn_off", data={"area_id": "k"})
    assert svc.called
    assert "preview failed" in out


@respx.mock
@pytest.mark.parametrize("key", ["label_id", "area_id", "floor_id", "device_id"])
async def test_hostile_id_refused(ctx: Any, key: str, caplog: pytest.LogCaptureFixture) -> None:
    tmpl = respx.post(f"{BASE}/template").mock(return_value=httpx.Response(200, text="[]"))
    svc = respx.post(f"{BASE}/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[])
    )
    out = await ha_call_service(ctx, "light", "turn_off", data={key: "x') }}{{ 7*7 }}"})
    assert out.startswith("Error:")
    assert not tmpl.called
    assert not svc.called
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING
    assert "REFUSED" in recs[0].getMessage()


@respx.mock
async def test_entity_id_forms_and_all(ctx: Any) -> None:
    respx.post(f"{BASE}/services/light/turn_off").mock(return_value=httpx.Response(200, json=[]))
    out = await ha_call_service(ctx, "light", "turn_off", entity_id="all", dry_run=True)
    assert "every entity of the `light` domain" in out
    out = await ha_call_service(
        ctx, "light", "turn_off", data={"entity_id": ["light.a", "light.b"]}, dry_run=True
    )
    assert "Targets resolved (2)" in out
    out = await ha_call_service(
        ctx, "light", "turn_off", entity_id="light.a, light.b", dry_run=True
    )
    assert "Targets resolved (2)" in out


@respx.mock
async def test_plain_call_output_unchanged_and_one_audit_line(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/services/light/turn_off").mock(return_value=httpx.Response(200, json=[]))
    out = await ha_call_service(ctx, "light", "turn_off", entity_id="light.a")
    assert out == (
        "Called `light.turn_off` on `light.a`\nService executed successfully (no state returned)."
    )
    assert len(_audit_records(caplog)) == 1


@respx.mock
async def test_audit_truncates_ids(ctx: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    ids = [f"light.l{i}" for i in range(25)]
    respx.post(f"{BASE}/template").mock(return_value=httpx.Response(200, text=json.dumps(ids)))
    respx.post(f"{BASE}/services/light/turn_off").mock(return_value=httpx.Response(200, json=[]))
    await ha_call_service(ctx, "light", "turn_off", data={"label_id": "all_lights"})
    msg = _audit_records(caplog)[0].getMessage()
    assert "light.l19" in msg
    assert "light.l20" not in msg
    assert "(+5 more)" in msg


@respx.mock
async def test_toggle_and_set_automation_audited_and_failure_warns(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/services/light/toggle").mock(return_value=httpx.Response(200, json=[]))
    await ha_toggle(ctx, "light.a")
    assert len(_audit_records(caplog)) == 1
    assert "ha_toggle 'light.toggle'" in _audit_records(caplog)[0].getMessage()

    caplog.clear()
    respx.post(f"{BASE}/services/automation/turn_off").mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await ha_set_automation(ctx, "automation.x", "disable")
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING


@respx.mock
async def test_trigger_automation_audited_and_failure_warns(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/services/automation/trigger").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{BASE}/states/automation.x").mock(
        return_value=httpx.Response(200, json={"entity_id": "automation.x", "state": "on"})
    )
    await ha_trigger_automation(ctx, "automation.x")
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert "ha_trigger_automation 'automation.trigger'" in recs[0].getMessage()
    assert recs[0].levelno == logging.INFO

    caplog.clear()
    respx.post(f"{BASE}/services/automation/trigger").mock(
        return_value=httpx.Response(400, text="bad value: secret-token")
    )
    with pytest.raises(httpx.HTTPStatusError):
        await ha_trigger_automation(ctx, "automation.x")
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING
    assert "status=400" in recs[0].getMessage()
    assert "secret-token" not in recs[0].getMessage()


@respx.mock
@pytest.mark.parametrize(
    ("domain", "entity_id"),
    [("light", "light.a\nFORGED LINE"), ("light\nFORGED LINE", "light.a")],
)
async def test_newline_in_caller_input_cannot_forge_audit_line(
    ctx: Any, caplog: pytest.LogCaptureFixture, domain: str, entity_id: str
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    await ha_call_service(ctx, domain, "turn_off", entity_id=entity_id, dry_run=True)
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert "\n" not in recs[0].getMessage()


@respx.mock
@pytest.mark.parametrize("value", ["all", "ALL", "All", " aLL "])
async def test_entity_id_all_any_case_noted_and_audited_as_all(
    ctx: Any, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    # HA: cv.comp_entity_ids = Any(entity_ids, All(Lower, Any("all", "none")))
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    svc = respx.post(f"{BASE}/services/light/turn_off").mock(
        return_value=httpx.Response(200, json=[])
    )
    out = await ha_call_service(ctx, "light", "turn_off", entity_id=value, dry_run=True)
    assert "every entity of the `light` domain" in out
    assert "Targets resolved (0): none" in out
    assert not svc.called
    msg = _audit_records(caplog)[0].getMessage()
    assert "resolved=all" in msg
    assert "ids=" not in msg

    caplog.clear()
    out = await ha_call_service(ctx, "light", "turn_off", entity_id=value)
    assert svc.called
    assert "every entity of the `light` domain" in out
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert "resolved=all" in recs[0].getMessage()


@respx.mock
async def test_all_with_group_target_audits_all_and_group_ids(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/template").mock(return_value=httpx.Response(200, text='["light.a"]'))
    await ha_call_service(
        ctx, "light", "turn_off", data={"entity_id": "ALL", "area_id": "kitchen"}, dry_run=True
    )
    msg = _audit_records(caplog)[0].getMessage()
    assert "resolved=all ids=['light.a']" in msg


@respx.mock
async def test_toggle_and_automation_all_audited_as_all(
    ctx: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    respx.post(f"{BASE}/services/homeassistant/toggle").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(f"{BASE}/services/automation/turn_off").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{BASE}/states/All").mock(
        return_value=httpx.Response(200, json={"entity_id": "All", "state": "off"})
    )
    await ha_toggle(ctx, "ALL")
    await ha_set_automation(ctx, "All", "disable")
    recs = _audit_records(caplog)
    assert len(recs) == 2
    assert all("resolved=all" in r.getMessage() for r in recs)


@respx.mock
@pytest.mark.parametrize("key", ["label_id", "area_id", "floor_id", "device_id"])
async def test_group_id_string_not_comma_split(
    ctx: Any, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    # HA validates group ids with All(ensure_list, [str]): a string is one id, never split.
    tmpl = respx.post(f"{BASE}/template").mock(return_value=httpx.Response(200, text="[]"))
    out = await ha_call_service(ctx, "light", "turn_off", data={key: "aa,bb"}, dry_run=True)
    assert out.startswith("Error:")
    assert "'aa,bb'" in out
    assert not tmpl.called
    recs = _audit_records(caplog)
    assert len(recs) == 1
    assert "REFUSED" in recs[0].getMessage()


@respx.mock
async def test_group_id_list_resolves_each_entity_id_string_still_split(ctx: Any) -> None:
    tmpl = respx.post(f"{BASE}/template").mock(
        return_value=httpx.Response(200, text='["light.k", "light.b"]')
    )
    out = await ha_call_service(
        ctx,
        "light",
        "turn_off",
        entity_id="light.x,light.y",
        data={"area_id": ["kitchen", "bath"]},
        dry_run=True,
    )
    template = json.loads(tmpl.calls[0].request.content)["template"]
    assert "area_entities('kitchen')" in template
    assert "area_entities('bath')" in template
    assert "Targets resolved (4)" in out
