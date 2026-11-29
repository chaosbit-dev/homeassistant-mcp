"""Tests for the label tools — gating, validation, read-merge-send, error surfacing."""

from __future__ import annotations

from typing import Any

import pytest

from homeassistant_mcp.ha_ws import HomeAssistantCommandError
from homeassistant_mcp.tools.registry import (
    ha_create_label,
    ha_get_registry,
    ha_update_device_labels,
    ha_update_entity_labels,
)
from tests.test_registry import FakeWS, _FakeContext, _settings


class LabelWS(FakeWS):
    """FakeWS plus labels on one entity and one device."""

    def __init__(
        self,
        *,
        read_raises: Exception | None = None,
        labels_raise: Exception | None = None,
        devices_raise: Exception | None = None,
        write_raises: Exception | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._read_raises = read_raises
        self._labels_raise = labels_raise
        self._devices_raise = devices_raise
        self._write_raises = write_raises

    async def update_entity_registry(self, entity_id: str, **changes: Any) -> dict[str, Any]:
        if self._write_raises:
            raise self._write_raises
        return await super().update_entity_registry(entity_id, **changes)

    async def update_device_registry(self, device_id: str, **changes: Any) -> dict[str, Any]:
        if self._write_raises:
            raise self._write_raises
        return await super().update_device_registry(device_id, **changes)

    async def list_label_registry(self) -> list[dict[str, Any]]:
        self._record("list_label_registry")
        if self._labels_raise:
            raise self._labels_raise
        return [
            {"name": "no id"},
            {"label_id": "a", "name": "A", "color": "red", "icon": None, "description": None},
            {"label_id": "b", "name": "B"},
            {"label_id": "c", "name": "C"},
        ]

    async def create_label(self, name: str, **fields: Any) -> dict[str, Any]:
        self._record("create_label", name=name, **fields)
        return {"label_id": "new_label", "name": name}

    async def get_entity_registry_entry(self, entity_id: str) -> dict[str, Any]:
        self._record("get_entity_registry_entry", entity_id=entity_id)
        if self._read_raises:
            raise self._read_raises
        if entity_id != "sensor.fridge":
            return {}
        return {"entity_id": entity_id, "labels": ["a", "b"]}

    async def list_device_registry(self) -> list[dict[str, Any]]:
        self._record("list_device_registry")
        if self._devices_raise:
            raise self._devices_raise
        return [{"id": "dev1", "name": "Fridge", "labels": ["a", "b"]}, {"id": "dev2"}]


def _ctx(ws: LabelWS, **kw: bool) -> _FakeContext:
    return _FakeContext(ws, _settings(**kw))


def _labels_sent(ws: LabelWS) -> list[Any]:
    return [c[1]["labels"] for c in ws.write_calls if "labels" in c[1]]


class TestReads:
    async def test_label_kind_lists_ids(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS()), kind="label")
        assert "`a`" in result and "red" in result

    async def test_entity_detail_has_labels(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS()), entity_id="sensor.fridge")
        assert "labels" in result and "`a`, `b`" in result

    async def test_device_table_has_labels_column(self) -> None:
        result = await ha_get_registry(_ctx(LabelWS()), kind="device")
        assert "Labels" in result and "`a`, `b`" in result


class TestGate:
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: ha_create_label(c, name="x"),
            lambda c: ha_update_entity_labels(c, "sensor.fridge", add=["c"]),
            lambda c: ha_update_device_labels(c, "dev1", add=["c"]),
        ],
    )
    async def test_refused_before_any_socket(self, call: Any) -> None:
        ws = LabelWS()
        result = await call(_ctx(ws, writes_enabled=False))
        assert result.startswith("Refused")
        assert ws.calls == []


class TestCreate:
    async def test_returns_label_id_and_passes_args(self) -> None:
        ws = LabelWS()
        result = await ha_create_label(_ctx(ws), name="Fridge", color="blue")
        assert "`new_label`" in result
        assert ws.calls == [
            (
                "create_label",
                {"name": "Fridge", "color": "blue", "icon": None, "description": None},
            )
        ]

    async def test_empty_name_refused(self) -> None:
        ws = LabelWS()
        assert "must not be empty" in await ha_create_label(_ctx(ws), name="  ")
        assert ws.calls == []

    async def test_ha_failure_surfaced(self) -> None:
        ws = LabelWS(raises=HomeAssistantCommandError("unauthorized", "not admin"))
        result = await ha_create_label(_ctx(ws), name="x")
        assert "Error creating label" in result and "not admin" in result


class TestUpdate:
    async def test_entity_add_keeps_existing(self) -> None:
        ws = LabelWS()
        await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["c"])
        assert _labels_sent(ws) == [["a", "b", "c"]]

    async def test_device_add_keeps_existing(self) -> None:
        ws = LabelWS()
        await ha_update_device_labels(_ctx(ws), "dev1", add=["c"])
        assert _labels_sent(ws) == [["a", "b", "c"]]

    async def test_remove_and_dedupe(self) -> None:
        ws = LabelWS()
        await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["c", "c"], remove=["a"])
        assert _labels_sent(ws) == [["b", "c"]]

    async def test_noop_skips_write(self) -> None:
        ws = LabelWS()
        result = await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["a"])
        assert "No change" in result
        assert ws.write_calls == []

    async def test_device_noop_skips_write(self) -> None:
        ws = LabelWS()
        result = await ha_update_device_labels(_ctx(ws), "dev1", remove=["c"])
        assert "No change" in result
        assert ws.write_calls == []

    async def test_unknown_label_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["nope"])
        assert "unknown label" in result
        assert ws.write_calls == []

    async def test_missing_entity_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_entity_labels(_ctx(ws), "sensor.gone", add=["c"])
        assert result.startswith("Refused")
        assert ws.write_calls == []

    async def test_missing_device_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_device_labels(_ctx(ws), "nope", add=["c"])
        assert result.startswith("Refused")
        assert ws.write_calls == []

    async def test_device_without_labels_key_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_device_labels(_ctx(ws), "dev2", add=["c"])
        assert result.startswith("Refused")
        assert ws.write_calls == []

    async def test_read_failure_refused(self) -> None:
        ws = LabelWS(read_raises=HomeAssistantCommandError("boom", "read failed"))
        result = await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["c"])
        assert "Error reading" in result
        assert ws.write_calls == []

    async def test_no_ids_given(self) -> None:
        ws = LabelWS()
        assert "provide at least one" in await ha_update_entity_labels(_ctx(ws), "sensor.fridge")
        assert ws.calls == []

    async def test_label_with_no_id_cannot_be_added(self) -> None:
        ws = LabelWS()
        result = await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["None"])
        assert "unknown label" in result
        assert ws.write_calls == []

    @pytest.mark.parametrize("knob", ["labels_raise", "devices_raise"])
    async def test_other_read_failures_refused(self, knob: str) -> None:
        err = HomeAssistantCommandError("boom", "read failed")
        ws = LabelWS(**{knob: err})
        result = await ha_update_device_labels(_ctx(ws), "dev1", add=["c"])
        assert "Error reading device labels" in result and "read failed" in result
        assert ws.write_calls == []

    async def test_entity_write_failure_surfaced(self) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("not_allowed", "nope"))
        result = await ha_update_entity_labels(_ctx(ws), "sensor.fridge", add=["c"])
        assert "Error updating entity labels" in result and "nope" in result

    async def test_device_write_failure_surfaced(self) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("not_allowed", "nope"))
        result = await ha_update_device_labels(_ctx(ws), "dev1", add=["c"])
        assert "Error updating device labels" in result and "nope" in result

    async def test_create_reply_without_label_id_fails_closed(self) -> None:
        class NoId(LabelWS):
            async def create_label(self, name: str, **fields: Any) -> dict[str, Any]:
                return {}

        result = await ha_create_label(_ctx(NoId()), name="x")
        assert "no `label_id`" in result
