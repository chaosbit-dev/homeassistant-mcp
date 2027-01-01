"""End to end over HTTP: a verified email decides the token, the tools and the audit name."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx
from starlette.testclient import TestClient

import homeassistant_mcp.ha_ws as ha_ws
from homeassistant_mcp.config import Settings
from homeassistant_mcp.household import HOUSEHOLD_TOOLS
from homeassistant_mcp.identity import IdentityError
from homeassistant_mcp.server import build_http_app, mcp
from tests.test_access import AUD, JWKS_URL, TEAM_DOMAIN, _make_key, _sign

if TYPE_CHECKING:
    from collections.abc import Iterator

HA = "http://ha.test:8123/api"
OWNER, HOUSE, STRANGER = "owner@example.com", "house@example.com", "stranger@example.com"
TOKENS = {OWNER: "owner-token", HOUSE: "house-token"}
IDENTITIES = [
    {"name": "olive", "emails": [OWNER], "role": "owner", "token_env": "HA_TOKEN"},
    {
        "name": "hugo",
        "emails": [HOUSE],
        "role": "household",
        "token_env": "HA_TOKEN_HOUSE",
        "deny_entities": ["switch.modem"],
    },
]


class FakeHA:
    """Answers the WebSocket API, recording which token sent which command."""

    def __init__(self) -> None:
        self.house_is_admin = False
        self.seen: list[tuple[str, str]] = []

    @asynccontextmanager
    async def connect(self, url: str) -> Any:
        _ = url
        yield FakeSocket(self)


class FakeSocket:
    def __init__(self, ha: FakeHA) -> None:
        self.ha, self.token = ha, ""
        self.out: list[dict[str, Any]] = [{"type": "auth_required"}]

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        if msg["type"] == "auth":
            self.token = msg["access_token"]
            self.out.append({"type": "auth_ok"})
            return
        self.ha.seen.append((self.token, msg["type"]))
        result: Any = []
        if msg["type"] == "auth/current_user":
            result = {"name": "x", "is_admin": self.ha.house_is_admin, "is_owner": False}
        self.out.append({"id": msg["id"], "type": "result", "success": True, "result": result})

    async def recv(self) -> str:
        return json.dumps(self.out.pop(0))


class Caller:
    def __init__(self, client: TestClient, key: Any) -> None:
        self.client, self.key = client, key
        self.session: dict[str, str] = {}

    def post(self, email: str, method: str, params: dict[str, Any], *, note: bool = False) -> Any:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not note:
            body["id"] = 1
        headers = {
            "Cf-Access-Jwt-Assertion": _sign(self.key, "k", email=email),
            "Accept": "application/json, text/event-stream",
            **self.session,
        }
        return self.client.post("/mcp", json=body, headers=headers)

    def open(self, email: str) -> None:
        self.session = {}
        params = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        }
        resp = self.post(email, "initialize", params)
        assert resp.status_code == 200, resp.text
        self.session = {"Mcp-Session-Id": resp.headers["mcp-session-id"]}
        self.post(email, "notifications/initialized", {}, note=True)

    def rpc(self, email: str, method: str, params: dict[str, Any]) -> Any:
        resp = self.post(email, method, params)
        assert resp.status_code == 200, resp.text
        data = [ln[5:] for ln in resp.text.split("\n") if ln.startswith("data:")]
        data = [d for d in data if d.strip()]
        return json.loads(data[-1] if data else resp.text)["result"]

    def call(self, email: str, tool: str, **arguments: Any) -> tuple[bool, str]:
        result = self.rpc(email, "tools/call", {"name": tool, "arguments": arguments})
        return bool(result.get("isError")), result["content"][0]["text"]

    def tools(self, email: str) -> set[str]:
        return {t["name"] for t in self.rpc(email, "tools/list", {})["tools"]}


@pytest.fixture
def fake_ha(monkeypatch: pytest.MonkeyPatch) -> FakeHA:
    fake = FakeHA()
    monkeypatch.setattr(ha_ws, "_default_connect", fake.connect)
    return fake


@pytest.fixture(scope="module")
def signer() -> tuple[Any, dict[str, Any]]:
    return _make_key("k")


@pytest.fixture
def services(signer: tuple[Any, dict[str, Any]]) -> Iterator[respx.Route]:
    """HA's REST API. Every service call lands on the returned route."""
    with respx.mock(assert_all_called=False) as router:
        router.get(JWKS_URL).mock(return_value=httpx.Response(200, json={"keys": [signer[1]]}))
        router.get(url__startswith=f"{HA}/states/").mock(
            return_value=httpx.Response(200, json={"entity_id": "x", "state": "on"})
        )
        yield router.post(url__startswith=f"{HA}/services/").mock(
            return_value=httpx.Response(200, json=[])
        )


@pytest.fixture
def caller(
    monkeypatch: pytest.MonkeyPatch,
    fake_ha: FakeHA,
    services: respx.Route,
    signer: tuple[Any, dict[str, Any]],
) -> Iterator[Caller]:
    for name, value in {
        "HA_URL": "http://ha.test:8123",
        "HA_TOKEN": TOKENS[OWNER],
        "HA_TOKEN_HOUSE": TOKENS[HOUSE],
        "HA_TRANSPORT": "http",
        "HA_ACCESS_AUD": AUD,
        "HA_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
        "HA_IDENTITIES": json.dumps(IDENTITIES),
    }.items():
        monkeypatch.setenv(name, value)
    with TestClient(build_http_app(Settings())) as client:
        yield Caller(client, signer[0])


def _tokens(route: respx.Route) -> list[str]:
    return [c.request.headers["authorization"].removeprefix("Bearer ") for c in route.calls]


def test_each_caller_acts_with_their_own_token(caller: Caller, services: respx.Route) -> None:
    for email in (OWNER, HOUSE):
        caller.open(email)
        assert caller.call(email, "ha_toggle", entity_id="switch.lamp", action="on")[0] is False
    assert _tokens(services) == [TOKENS[OWNER], TOKENS[HOUSE]]


def test_someone_elses_session_does_not_lend_their_token(
    caller: Caller, services: respx.Route
) -> None:
    caller.open(OWNER)
    caller.call(HOUSE, "ha_toggle", entity_id="switch.lamp", action="on")
    assert TOKENS[OWNER] not in _tokens(services)


def test_unknown_email_is_forbidden(
    caller: Caller, services: respx.Route, caplog: pytest.LogCaptureFixture
) -> None:
    resp = caller.post(STRANGER, "tools/list", {})
    assert resp.status_code == 403
    assert not services.called
    assert "caller=unknown REFUSED" in caplog.text
    assert STRANGER not in caplog.text


def test_email_match_ignores_case(caller: Caller) -> None:
    caller.open(HOUSE.upper())


def test_tool_lists_by_role(caller: Caller) -> None:
    caller.open(OWNER)
    everything = caller.tools(OWNER)
    assert everything == set(mcp._tool_manager._tools)
    caller.open(HOUSE)
    assert caller.tools(HOUSE) == HOUSEHOLD_TOOLS < everything


@pytest.mark.parametrize("tool", ["ha_rename_entity", "ha_set_automation", "ha_delete_person"])
def test_owner_tools_are_refused_by_name(
    caller: Caller, services: respx.Route, caplog: pytest.LogCaptureFixture, tool: str
) -> None:
    caller.open(HOUSE)
    failed, text = caller.call(HOUSE, tool, entity_id="automation.a", action="disable")
    assert (failed, text) == (True, "Unknown tool.")
    assert not services.called
    assert f"caller=hugo tool={tool} REFUSED" in caplog.text


def test_refused_service_reaches_neither_ha_nor_silence(
    caller: Caller, services: respx.Route, caplog: pytest.LogCaptureFixture
) -> None:
    caller.open(HOUSE)
    for args in (
        {"domain": "rest_command", "service": "x"},
        {"domain": "switch", "service": "turn_off", "entity_id": "switch.modem"},
        {"domain": "light", "service": "turn_off", "data": {"area_id": "den"}},
    ):
        failed, text = caller.call(HOUSE, "ha_call_service", **args)
        assert failed, text
    assert not services.called
    assert caplog.text.count("caller=hugo tool=ha_call_service REFUSED") == 3


def test_changes_are_audited_by_name_and_reads_are_not(
    caller: Caller, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
    caller.open(HOUSE)
    caller.call(HOUSE, "ha_get_entity_state", entity_id="light.a")
    assert "caller=hugo" not in caplog.text
    # ha_set_light writes no audit line of its own.
    caller.call(HOUSE, "ha_set_light", entity_id="light.a")
    assert "caller=hugo tool=ha_set_light done" in caplog.text
    caller.call(OWNER, "ha_toggle", entity_id="light.a")
    assert "caller=olive ha_toggle 'light.toggle'" in caplog.text
    assert HOUSE not in caplog.text


def test_household_token_of_an_admin_is_refused(
    caller: Caller, fake_ha: FakeHA, services: respx.Route
) -> None:
    fake_ha.house_is_admin = True
    caller.open(HOUSE)
    failed, text = caller.call(HOUSE, "ha_toggle", entity_id="light.a")
    assert failed and "admin account" in text
    assert not services.called
    # Checked again on the next call, so replacing the account's rights is enough.
    fake_ha.house_is_admin = False
    assert caller.call(HOUSE, "ha_toggle", entity_id="light.a")[0] is False
    caller.call(HOUSE, "ha_toggle", entity_id="light.a")
    assert fake_ha.seen.count((TOKENS[HOUSE], "auth/current_user")) == 2


def test_household_area_read_uses_only_their_token(caller: Caller, fake_ha: FakeHA) -> None:
    caller.open(HOUSE)
    assert caller.call(HOUSE, "ha_list_areas") == (False, "No areas configured in Home Assistant.")
    assert {token for token, _ in fake_ha.seen} == {TOKENS[HOUSE]}


def test_http_server_will_not_start_without_identities(
    caller: Caller, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HA_IDENTITIES", "[]")
    with pytest.raises(IdentityError, match="empty"):
        build_http_app(Settings())
