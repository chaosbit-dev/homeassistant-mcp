"""The identity list: what stops the server from starting."""

from __future__ import annotations

import json
from typing import Any

import pytest

from homeassistant_mcp.config import Settings
from homeassistant_mcp.identity import IdentityError, load_identities

ENV = {"HA_TOKEN": "owner-token", "HA_TOKEN_B": "b-token"}
OWNER = {"name": "a", "emails": ["A@example.com", "a2@x.com"], "role": "owner"}
OWNER["token_env"] = "HA_TOKEN"
HOUSE = {"name": "b", "emails": ["b@example.com"], "role": "household", "token_env": "HA_TOKEN_B"}


def _settings(*entries: dict[str, Any], **kw: Any) -> Settings:
    return Settings(url="http://ha.test:8123", token="owner-token", identities=entries, **kw)


def test_env_json_loads_and_emails_are_lowercased(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HA_URL", "http://ha.test:8123")
    monkeypatch.setenv("HA_TOKEN", "owner-token")
    monkeypatch.setenv("HA_IDENTITIES", json.dumps([OWNER, HOUSE]))
    found = load_identities(Settings(), ENV)
    assert set(found) == {"a@example.com", "a2@x.com", "b@example.com"}
    assert found["a2@x.com"].name == "a"
    assert (found["b@example.com"].token, found["b@example.com"].role) == ("b-token", "household")


def test_admin_ws_token_goes_to_the_owner_only() -> None:
    found = load_identities(_settings(OWNER, HOUSE, ws_token="ws-admin"), ENV)
    assert found["a@example.com"].ws_token == "ws-admin"
    assert found["b@example.com"].ws_token == "b-token"


def test_tokens_are_not_in_the_repr() -> None:
    found = load_identities(_settings(OWNER, HOUSE), ENV)
    assert "token" not in repr(found["a@example.com"])


@pytest.mark.parametrize(
    ("entries", "env", "match"),
    [
        ([], ENV, "empty"),
        ([OWNER, HOUSE], {"HA_TOKEN": "owner-token"}, "HA_TOKEN_B is not set"),
        ([OWNER, HOUSE], {**ENV, "HA_TOKEN_B": "  "}, "HA_TOKEN_B is not set"),
        ([OWNER, {**HOUSE, "emails": ["a@EXAMPLE.com"]}], ENV, "repeats an email"),
        ([OWNER, {**HOUSE, "emails": [" "]}], ENV, "empty email"),
        ([OWNER, {**HOUSE, "name": "a"}], ENV, "more than once"),
        ([OWNER, {**HOUSE, "token_env": "HA_TOKEN"}], ENV, "shares a token"),
        ([{**OWNER, "deny_entities": ["button.x"]}], ENV, "drop deny_entities"),
    ],
)
def test_unusable_list_is_refused(entries: list[Any], env: dict[str, str], match: str) -> None:
    with pytest.raises(IdentityError, match=match) as exc:
        load_identities(_settings(*entries), env)
    assert "owner-token" not in str(exc.value)


def test_one_admin_ws_token_cannot_serve_two_owners() -> None:
    second = {**HOUSE, "role": "owner"}
    with pytest.raises(IdentityError, match="one owner"):
        load_identities(_settings(OWNER, second, ws_token="ws-admin"), ENV)
    assert len(load_identities(_settings(OWNER, second), ENV)) == 3


@pytest.mark.parametrize(
    "change",
    [
        {"email": "private@example.com"},
        {"emails": "private@example.com"},
        {"token_env": "eyJhbGciOi.private@example.com"},
    ],
)
def test_startup_errors_never_show_what_was_configured(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HA_URL", "http://ha.test:8123")
    monkeypatch.setenv("HA_TOKEN", "owner-token")
    monkeypatch.setenv("HA_IDENTITIES", json.dumps([{**HOUSE, **change}]))
    with pytest.raises(ValueError) as exc:
        Settings()
    assert "private" not in str(exc.value)


@pytest.mark.parametrize(
    "change", [{"role": "admin"}, {"name": "b\n"}, {"name": "%s"}, {"emails": []}, {"mode": "x"}]
)
def test_malformed_entry_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _settings({**HOUSE, **change})
