"""Tests for the label tools — gating, validation, read-merge-send, error surfacing."""

from __future__ import annotations

from typing import Any

import pytest

from homeassistant_mcp.ha_ws import HomeAssistantCommandError
from homeassistant_mcp.tools.registry import (
    ha_create_label,
    ha_delete_label,
    ha_get_registry,
    ha_update_device_labels,
    ha_update_entity_labels,
    ha_update_label,
)
from tests.test_registry import FakeWS, _FakeContext, _settings


class LabelWS(FakeWS):
    """FakeWS plus labels on one entity and one device."""

    def __init__(
        self,
        *,
        entities_raise: Exception | None = None,
        areas_raise: Exception | None = None,
        read_raises: Exception | None = None,
        labels_raise: Exception | None = None,
        devices_raise: Exception | None = None,
        write_raises: Exception | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._entities_raise = entities_raise
        self._areas_raise = areas_raise
        self._read_raises = read_raises
        self._labels_raise = labels_raise
        self._devices_raise = devices_raise
        self._write_raises = write_raises

    async def list_entity_registry(self) -> list[dict[str, Any]]:
        self._record("list_entity_registry")
        if self._entities_raise:
            raise self._entities_raise
        return [
            {"entity_id": "sensor.fridge", "labels": ["a", "b"]},
            {"entity_id": "light.kitchen", "labels": ["b"]},
            {"entity_id": "light.none"},
        ]

    async def list_area_registry(self) -> list[dict[str, Any]]:
        self._record("list_area_registry")
        if self._areas_raise:
            raise self._areas_raise
        return [
            {"area_id": "kitchen", "name": "Kitchen", "labels": ["a"], "floor_id": "ground"},
            {"area_id": "hall", "name": "Hall", "labels": []},
        ]

    async def update_label(self, label_id: str, **fields: Any) -> dict[str, Any]:
        self._record("update_label", label_id=label_id, **fields)
        if self._write_raises:
            raise self._write_raises
        return {"label_id": label_id, "name": fields.get("name") or "A"}

    async def delete_label(self, label_id: str) -> None:
        self._record("delete_label", label_id=label_id)
        if self._write_raises:
            raise self._write_raises

    async def update_entity_registry(self, entity_id: str, **changes: Any) -> dict[str, Any]:
        if self._write_raises:
            raise self._write_raises
        return await super().update_entity_registry(entity_id, **changes)

    async def update_area(
        self, area_id: str, name: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        if self._write_raises:
            raise self._write_raises
        return await super().update_area(area_id, name, **fields)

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
            lambda c: ha_update_label(c, "a", name="x"),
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


class TestUpdateLabel:
    async def test_sends_only_passed_keys(self) -> None:
        ws = LabelWS()
        result = await ha_update_label(_ctx(ws), "a", name="Renamed")
        assert "Updated label" in result
        assert ws.write_calls == [
            (
                "update_label",
                {
                    "label_id": "a",
                    "name": "Renamed",
                    "color": None,
                    "icon": None,
                    "description": None,
                },
            )
        ]

    async def test_empty_string_passed_through_to_clear(self) -> None:
        ws = LabelWS()
        await ha_update_label(_ctx(ws), "a", color="", icon="", description="")
        kwargs = ws.write_calls[0][1]
        assert kwargs["color"] == "" and kwargs["icon"] == "" and kwargs["description"] == ""
        assert kwargs["name"] is None

    async def test_unknown_label_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_label(_ctx(ws), "nope", name="x")
        assert result.startswith("Refused") and "unknown label" in result
        assert ws.write_calls == []

    async def test_nothing_to_change_refused(self) -> None:
        ws = LabelWS()
        assert "provide at least one" in await ha_update_label(_ctx(ws), "a")
        assert ws.calls == []

    async def test_empty_name_refused(self) -> None:
        ws = LabelWS()
        assert "must not be empty" in await ha_update_label(_ctx(ws), "a", name=" ")
        assert ws.calls == []

    async def test_bad_id_refused(self) -> None:
        ws = LabelWS()
        result = await ha_update_label(_ctx(ws), "A b", name="x")
        assert "label_id" in result
        assert ws.calls == []

    async def test_registry_read_failure_refused(self) -> None:
        ws = LabelWS(labels_raise=HomeAssistantCommandError("boom", "read failed"))
        result = await ha_update_label(_ctx(ws), "a", name="x")
        assert "Error reading label registry" in result
        assert ws.write_calls == []

    async def test_ha_failure_surfaced(self) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("name_in_use", "duplicate name"))
        result = await ha_update_label(_ctx(ws), "a", name="B")
        assert "Error updating label" in result and "duplicate name" in result


class TestDeleteLabel:
    async def test_needs_both_gates(self) -> None:
        ws = LabelWS()
        result = await ha_delete_label(_ctx(ws, destructive_enabled=False), "a", confirm=True)
        assert result.startswith("Refused") and "DESTRUCTIVE" in result
        assert ws.calls == []
        result = await ha_delete_label(
            _ctx(ws, writes_enabled=False, destructive_enabled=True), "a", confirm=True
        )
        assert result.startswith("Refused")
        assert ws.calls == []

    async def test_dry_run_lists_carriers_and_deletes_nothing(self) -> None:
        ws = LabelWS(related={"automation": ["automation.x"], "person": ["person.p"]})
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "a")
        assert "DRY RUN" in result
        assert "`sensor.fridge`" in result and "`light.kitchen`" not in result
        assert "`Fridge`" in result  # device
        assert "`Kitchen`" in result  # area
        assert "automation.x" in result and "person.p" not in result
        assert ("search_related", {"item_type": "label", "item_id": "a"}) in ws.calls
        assert ws.write_calls == []

    async def test_preview_truncates_at_25(self) -> None:
        class Many(LabelWS):
            async def list_entity_registry(self) -> list[dict[str, Any]]:
                return [{"entity_id": f"light.l{i}", "labels": ["a"]} for i in range(30)]

        result = await ha_delete_label(_ctx(Many(), destructive_enabled=True), "a")
        assert "... and 5 more" in result and "`light.l24`" in result
        assert "`light.l25`" not in result

    async def test_confirm_sends_exactly_one_delete(self) -> None:
        ws = LabelWS()
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "a", confirm=True)
        assert result.startswith("Deleted label")
        assert ws.write_calls == [("delete_label", {"label_id": "a"})]

    async def test_unknown_label_refused(self) -> None:
        ws = LabelWS()
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "nope", confirm=True)
        assert "no label" in result
        assert ws.write_calls == []

    @pytest.mark.parametrize(
        "knob",
        ["labels_raise", "entities_raise", "devices_raise", "areas_raise", "related_raises"],
    )
    async def test_preview_failure_blocks_delete(self, knob: str) -> None:
        ws = LabelWS(**{knob: HomeAssistantCommandError("boom", "preview failed")})
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "a", confirm=True)
        assert "nothing was deleted" in result and "preview failed" in result
        assert ws.write_calls == []

    async def test_ha_failure_surfaced(self) -> None:
        ws = LabelWS(write_raises=HomeAssistantCommandError("not_found", "gone"))
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "a", confirm=True)
        assert "Error deleting label" in result and "gone" in result

    async def test_areas_without_labels_key_block_delete(self) -> None:
        class NoAreaLabels(LabelWS):
            async def list_area_registry(self) -> list[dict[str, Any]]:
                return [{"area_id": "kitchen", "name": "Kitchen"}]

        ws = NoAreaLabels()
        result = await ha_delete_label(_ctx(ws, destructive_enabled=True), "a", confirm=True)
        assert "nothing was deleted" in result and "area registry" in result
        assert ws.write_calls == []


class TestUpdateLabelNoop:
    async def test_same_values_refused(self) -> None:
        ws = LabelWS()  # label "a": name A, color red, icon None, description None
        result = await ha_update_label(_ctx(ws), "a", name="A", color="red", icon="")
        assert "No change" in result
        assert ws.write_calls == []

    async def test_one_differing_value_sends(self) -> None:
        ws = LabelWS()
        await ha_update_label(_ctx(ws), "a", name="A", color="blue")
        assert len(ws.write_calls) == 1
