"""Tests for floors and area labels — gating, validation, partial updates, audit lines."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from homeassistant_mcp.ha_ws import HomeAssistantCommandError
from homeassistant_mcp.tools.registry import (
    ha_assign_area_floor,
    ha_create_floor,
    ha_get_registry,
    ha_rename_area,
    ha_update_area_labels,
)
from tests.test_registry import _FakeContext, _settings
from tests.test_registry_labels import LabelWS

AUDIT = "homeassistant_mcp.audit"


def _ctx(ws: LabelWS, **kw: bool) -> _FakeContext:
    return _FakeContext(ws, _settings(**kw))


def _area_updates(ws: LabelWS) -> list[dict[str, Any]]:
    return [c[1] for c in ws.calls if c[0] == "update_area"]


class TestGate:
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            (ha_create_floor, ("Upstairs",)),
            (ha_assign_area_floor, ("kitchen", "upstairs")),
            (ha_update_area_labels, ("kitchen", ["b"])),
        ],
    )
    async def test_refused_before_any_socket(
        self, tool: Any, args: tuple[Any, ...], caplog: pytest.LogCaptureFixture
    ) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await tool(_ctx(ws, writes_enabled=False), *args)
        assert "Refused" in result and "HA_REGISTRY_WRITE_ENABLED" in result
        assert ws.calls == []
        assert any(r.levelno == logging.WARNING and "REFUSED" in r.message for r in caplog.records)


class TestGetRegistry:
    async def test_floor_listing(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS()), kind="floor")
        assert "`upstairs`" in result and "`ground`" in result
        assert "| Floor | Floor ID | Level |" in result
        # ordered by level, unset level last
        assert result.index("Ground") < result.index("Upstairs") < result.index("Attic")

    async def test_floor_listing_ungated(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS(), writes_enabled=False), kind="floor")
        assert "`ground`" in result

    async def test_area_table_has_floor_and_labels(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS()), kind="area")
        assert "| Area | Area ID | Floor | Labels |" in result
        assert "| Kitchen | `kitchen` | `ground` | `a` |" in result
        assert "| Hall | `hall` | — | — |" in result

    async def test_error_text_names_floor(self) -> None:
        assert "floor" in await ha_get_registry(_ctx(LabelWS()), kind="nope")


class TestCreateFloor:
    async def test_creates_and_audits(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_create_floor(_ctx(ws), "Upstairs", level=1)
        assert "`upstairs`" in result
        assert ws.calls == [("create_floor", {"name": "Upstairs", "level": 1})]
        assert any("registry.create_floor" in r.message for r in caplog.records)

    async def test_empty_name_refused(self) -> None:
        ws = LabelWS()
        assert "must not be empty" in await ha_create_floor(_ctx(ws), "  ")
        assert ws.calls == []

    async def test_failure_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS(raises=HomeAssistantCommandError("invalid_format", "bad"))
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_create_floor(_ctx(ws), "X")
        assert "Error creating floor" in result
        assert any(r.levelno == logging.WARNING and "FAILED" in r.message for r in caplog.records)


class TestAssignAreaFloor:
    async def test_assigns(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_assign_area_floor(_ctx(ws), "kitchen", "upstairs")
        assert "Assigned" in result
        assert _area_updates(ws) == [{"area_id": "kitchen", "floor_id": "upstairs"}]
        assert any("registry.assign_area_floor" in r.message for r in caplog.records)

    async def test_padded_floor_id_is_normalised_before_send(self) -> None:
        ws = LabelWS()
        await ha_assign_area_floor(_ctx(ws), "kitchen", "  upstairs ")
        assert _area_updates(ws) == [{"area_id": "kitchen", "floor_id": "upstairs"}]

    async def test_whitespace_floor_clears(self) -> None:
        ws = LabelWS()
        await ha_assign_area_floor(_ctx(ws), "kitchen", "   ")
        assert _area_updates(ws) == [{"area_id": "kitchen", "floor_id": ""}]

    async def test_empty_floor_clears(self) -> None:
        ws = LabelWS()
        result = await ha_assign_area_floor(_ctx(ws), "kitchen", "")
        assert "Removed" in result
        assert _area_updates(ws) == [{"area_id": "kitchen", "floor_id": ""}]
        assert "list_floor_registry" not in [c[0] for c in ws.calls]

    async def test_unknown_floor_refused(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_assign_area_floor(_ctx(ws), "kitchen", "nope")
        assert "unknown floor" in result
        assert _area_updates(ws) == []
        assert any(r.levelno == logging.WARNING and "REFUSED" in r.message for r in caplog.records)

    async def test_unknown_area_refused(self) -> None:
        ws = LabelWS()
        result = await ha_assign_area_floor(_ctx(ws), "nope", "upstairs")
        assert "unknown area" in result
        assert _area_updates(ws) == []

    async def test_read_error_blocks_write(self) -> None:
        ws = LabelWS(areas_raise=HomeAssistantCommandError("x", "boom"))
        result = await ha_assign_area_floor(_ctx(ws), "kitchen", "upstairs")
        assert "Error reading" in result
        assert _area_updates(ws) == []

    async def test_write_failure_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("x", "boom"))
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_assign_area_floor(_ctx(ws), "kitchen", "upstairs")
        assert "Error assigning" in result
        assert any(r.levelno == logging.WARNING and "FAILED" in r.message for r in caplog.records)


class TestUpdateAreaLabels:
    async def test_merges_with_current(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_update_area_labels(_ctx(ws), "kitchen", add=["b"])
        assert "`a`, `b`" in result
        assert _area_updates(ws) == [{"area_id": "kitchen", "labels": ["a", "b"]}]
        assert any("registry.update_area_labels" in r.message for r in caplog.records)

    async def test_remove(self) -> None:
        ws = LabelWS()
        await ha_update_area_labels(_ctx(ws), "kitchen", add=["c"], remove=["a"])
        assert _area_updates(ws) == [{"area_id": "kitchen", "labels": ["c"]}]

    async def test_unchanged_skips_write(self) -> None:
        ws = LabelWS()
        result = await ha_update_area_labels(_ctx(ws), "kitchen", add=["a"])
        assert "No change" in result
        assert _area_updates(ws) == []

    async def test_unknown_label_refused(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS()
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_update_area_labels(_ctx(ws), "kitchen", add=["zzz"])
        assert "unknown label id" in result
        assert _area_updates(ws) == []
        assert any(r.levelno == logging.WARNING and "REFUSED" in r.message for r in caplog.records)

    async def test_unknown_area_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_area_labels(_ctx(ws), "nope", add=["a"])
        assert "Refused" in result and "nope" in result
        assert _area_updates(ws) == []

    async def test_area_without_labels_key_refused(self) -> None:
        class NoLabels(LabelWS):
            async def list_area_registry(self) -> list[dict[str, Any]]:
                return [{"area_id": "kitchen", "name": "Kitchen"}]

        ws = NoLabels()
        result = await ha_update_area_labels(_ctx(ws), "kitchen", add=["a"])
        assert "Refused" in result
        assert _area_updates(ws) == []

    async def test_needs_a_label(self) -> None:
        ws = LabelWS()
        assert "at least one" in await ha_update_area_labels(_ctx(ws), "kitchen")
        assert ws.calls == []

    async def test_write_failure_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("x", "boom"))
        with caplog.at_level(logging.INFO, logger=AUDIT):
            result = await ha_update_area_labels(_ctx(ws), "kitchen", add=["b"])
        assert "Error updating area labels" in result
        assert any(r.levelno == logging.WARNING and "FAILED" in r.message for r in caplog.records)


class TestRenameKeepsPayloadNameOnly:
    async def test_rename_sends_name_only(self) -> None:
        ws = LabelWS()
        await ha_rename_area(_ctx(ws), "kitchen", "Galley")
        assert _area_updates(ws) == [{"area_id": "kitchen", "name": "Galley"}]
