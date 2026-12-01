"""Tests for batch registry writes: preview by default, one read per registry, fail-whole."""

from __future__ import annotations

import logging
from typing import Any

import pytest  # noqa: TC002 — used in annotations only, kept for clarity

from homeassistant_mcp.ha_ws import HomeAssistantCommandError
from homeassistant_mcp.tools.registry import (
    ha_assign_device_area,
    ha_assign_entity_area,
    ha_disable_entity,
    ha_rename_device,
    ha_rename_entity,
    ha_update_device_labels,
    ha_update_entity_labels,
)
from tests.test_registry import FakeWS, _FakeContext, _settings


class BatchWS(FakeWS):
    """FakeWS with three labelled entities/devices; writes to `fail` ids raise."""

    def __init__(self, *, fail: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._fail = fail

    async def list_entity_registry(self) -> list[dict[str, Any]]:
        self._record("list_entity_registry")
        return [
            {"entity_id": "light.a", "name": "A", "area_id": None, "disabled_by": None,
             "labels": ["x"]},
            {"entity_id": "light.b", "name": "B", "area_id": "hall", "disabled_by": "user",
             "labels": []},
            {"entity_id": "light.c", "name": "C", "area_id": None, "disabled_by": None,
             "labels": ["x", "y"]},
        ]  # fmt: skip

    async def list_device_registry(self) -> list[dict[str, Any]]:
        self._record("list_device_registry")
        return [
            {"id": "d1", "name_by_user": None, "area_id": None, "labels": ["x"]},
            {"id": "d2", "name_by_user": "Old", "area_id": "hall", "labels": []},
        ]

    async def list_label_registry(self) -> list[dict[str, Any]]:
        self._record("list_label_registry")
        return [{"label_id": "x"}, {"label_id": "y"}, {"label_id": "z"}]

    async def update_entity_registry(self, entity_id: str, **changes: Any) -> dict[str, Any]:
        if entity_id in self._fail:
            self._record("update_entity_registry", entity_id=entity_id, **changes)
            raise HomeAssistantCommandError("boom", "it broke")
        return await super().update_entity_registry(entity_id, **changes)

    async def update_device_registry(self, device_id: str, **changes: Any) -> dict[str, Any]:
        if device_id in self._fail:
            self._record("update_device_registry", device_id=device_id, **changes)
            raise HomeAssistantCommandError("boom", "it broke")
        return await super().update_device_registry(device_id, **changes)

    def count(self, call: str) -> int:
        return sum(1 for c in self.calls if c[0] == call)


def _ctx(ws: BatchWS, **kw: bool) -> _FakeContext:
    return _FakeContext(ws, _settings(**kw))


def _audit_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "homeassistant_mcp.audit"]


class TestSingleUnchanged:
    async def test_single_id_applies_directly_with_old_output(self) -> None:
        ws = BatchWS()
        result = await ha_disable_entity(_ctx(ws), "light.a")
        assert result == "Disabled `light.a`."
        assert [c[0] for c in ws.write_calls] == ["update_entity_registry"]
        assert ws.count("list_entity_registry") == 0

    async def test_one_item_list_applies_directly(self) -> None:
        ws = BatchWS()
        result = await ha_disable_entity(_ctx(ws), ["light.a"])
        assert result == "Disabled `light.a`."
        assert len(ws.write_calls) == 1

    async def test_one_item_rename_list_applies_directly(self) -> None:
        ws = BatchWS()
        result = await ha_rename_device(_ctx(ws), [{"id": "d1", "name": "New"}])
        assert result == "Renamed device `d1` to **New**."


class TestPreview:
    async def test_multi_target_defaults_to_preview_without_writes(self) -> None:
        ws = BatchWS()
        result = await ha_disable_entity(_ctx(ws), ["light.a", "light.b"])
        assert ws.write_calls == []
        assert "NOTHING was written" in result
        assert "`light.a`: — → `user`" in result
        assert "`light.b`: No change" in result

    async def test_dry_run_false_applies_only_changes(self) -> None:
        ws = BatchWS()
        result = await ha_disable_entity(_ctx(ws), ["light.a", "light.b"], dry_run=False)
        assert [c[1]["entity_id"] for c in ws.write_calls] == ["light.a"]
        assert "1 applied, 1 unchanged, 0 failed" in result

    async def test_label_batch_merges_per_target(self) -> None:
        ws = BatchWS()
        await ha_update_entity_labels(
            _ctx(ws), ["light.a", "light.b", "light.c"], add=["y"], dry_run=False
        )
        sent = {c[1]["entity_id"]: c[1]["labels"] for c in ws.write_calls}
        assert sent == {"light.a": ["x", "y"], "light.b": ["y"]}  # c already has y

    async def test_device_labels_preview(self) -> None:
        ws = BatchWS()
        result = await ha_update_device_labels(_ctx(ws), ["d1", "d2"], remove=["x"])
        assert ws.write_calls == []
        assert "`d1`: `x` → —" in result

    async def test_area_batches(self) -> None:
        ws = BatchWS()
        await ha_assign_entity_area(_ctx(ws), ["light.a", "light.b"], "hall", dry_run=False)
        await ha_assign_device_area(_ctx(ws), ["d1", "d2"], "", dry_run=False)
        assert [(c[0], c[1].get("area_id")) for c in ws.write_calls] == [
            ("update_entity_registry", "hall"),
            ("update_device_registry", None),
        ]

    async def test_rename_list_applies(self) -> None:
        ws = BatchWS()
        items = [{"id": "light.a", "name": "Lamp"}, {"id": "light.b", "name": "B"}]
        result = await ha_rename_entity(_ctx(ws), items, dry_run=False)
        assert [(c[1]["entity_id"], c[1]["name"]) for c in ws.write_calls] == [("light.a", "Lamp")]
        assert "1 applied, 1 unchanged" in result
        await ha_rename_device(_ctx(ws), [{"id": "d1", "name": "P"}, {"id": "d2", "name": "Q"}])
        assert len(ws.write_calls) == 1  # device preview wrote nothing


class TestReadsOnce:
    async def test_registries_read_once_per_batch(self) -> None:
        ws = BatchWS()
        await ha_update_entity_labels(
            _ctx(ws), ["light.a", "light.b", "light.c"], add=["z"], dry_run=False
        )
        assert ws.count("list_entity_registry") == 1
        assert ws.count("list_label_registry") == 1
        assert ws.count("get_entity_registry_entry") == 0
        await ha_update_device_labels(_ctx(ws), ["d1", "d2"], add=["z"], dry_run=False)
        assert ws.count("list_device_registry") == 1


class TestRefusals:
    async def test_unknown_target_refuses_whole_batch(self) -> None:
        ws = BatchWS()
        result = await ha_disable_entity(_ctx(ws), ["light.a", "light.nope"], dry_run=False)
        assert "Refused" in result and "`light.nope`" in result
        assert ws.write_calls == []

    async def test_unknown_label_refuses_whole_batch(self) -> None:
        ws = BatchWS()
        result = await ha_update_entity_labels(
            _ctx(ws), ["light.a", "light.b"], add=["ghost"], dry_run=False
        )
        assert "Refused" in result and "`ghost`" in result
        assert ws.write_calls == []

    async def test_gate_off_refuses_before_any_socket_even_for_preview(self) -> None:
        ws = BatchWS()
        ctx = _ctx(ws, writes_enabled=False)
        calls = [
            ha_disable_entity(ctx, ["light.a", "light.b"]),
            ha_update_device_labels(ctx, ["d1", "d2"], add=["x"]),
            ha_rename_entity(ctx, [{"id": "light.a", "name": "n"}] * 2),
        ]
        for call in calls:
            assert "Refused" in await call
        assert ws.calls == []

    async def test_cap(self) -> None:
        ws = BatchWS()
        ids = [f"light.n{i}" for i in range(101)]
        result = await ha_disable_entity(_ctx(ws), ids)
        assert "101" in result and "100" in result
        assert ws.calls == []

    async def test_rename_list_with_new_entity_id_refused(self) -> None:
        ws = BatchWS()
        result = await ha_rename_entity(
            _ctx(ws),
            [{"id": "light.a", "name": "A"}, {"id": "light.b", "name": "B"}],
            new_entity_id="light.z",
        )
        assert "Refused" in result
        assert ws.calls == []

    async def test_bad_rename_item_refused(self) -> None:
        ws = BatchWS()
        result = await ha_rename_device(_ctx(ws), [{"id": "d1"}, {"id": "d2", "name": "x"}])  # type: ignore[list-item]
        assert result.startswith("Error")
        assert ws.calls == []


class TestFailureAndAudit:
    async def test_failure_does_not_abort_rest(self) -> None:
        ws = BatchWS(fail=("light.a",))
        result = await ha_assign_entity_area(
            _ctx(ws), ["light.a", "light.c"], "hall", dry_run=False
        )
        assert [c[1]["entity_id"] for c in ws.write_calls] == ["light.a", "light.c"]
        assert "1 applied, 0 unchanged, 1 failed" in result
        assert "it broke" in result

    async def test_one_audit_record_per_target_plus_summary(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
        ws = BatchWS(fail=("light.c",))
        await ha_assign_entity_area(
            _ctx(ws), ["light.a", "light.b", "light.c"], "kitchen", dry_run=False
        )
        records = _audit_records(caplog)
        messages = [r.getMessage() for r in records]
        assert sum("before=" in m and "FAILED" not in m for m in messages) == 2
        assert sum("FAILED" in m and "light.c" in m for m in messages) == 1
        assert "targets=3 applied=2 failed=1 dry_run=False" in messages[-1]
        assert [r.levelno for r in records if "FAILED" in r.getMessage()] == [logging.WARNING]

    async def test_preview_logs_summary_with_dry_run_true(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
        await ha_disable_entity(_ctx(BatchWS()), ["light.a", "light.c"])
        assert any("dry_run=True" in r.getMessage() for r in _audit_records(caplog))


class TestReviewFixes:
    async def test_explicit_dry_run_on_single_id_previews(self) -> None:
        ws = BatchWS()
        ctx = _ctx(ws)
        for result in (
            await ha_disable_entity(ctx, "light.a", dry_run=True),
            await ha_disable_entity(ctx, ["light.a"], dry_run=True),
            await ha_assign_device_area(ctx, "d1", "hall", dry_run=True),
            await ha_update_entity_labels(ctx, "light.a", add=["y"], dry_run=True),
            await ha_rename_entity(ctx, "light.a", name="Lamp", dry_run=True),
            await ha_rename_device(ctx, "d1", "New", dry_run=True),
        ):
            assert "NOTHING was written" in result
        assert ws.write_calls == []

    async def test_explicit_dry_run_with_new_entity_id_refused(self) -> None:
        ws = BatchWS()
        result = await ha_rename_entity(_ctx(ws), "light.a", new_entity_id="light.z", dry_run=True)
        assert "Refused" in result
        assert ws.calls == []

    async def test_non_ha_exception_mid_batch_is_recorded(self) -> None:
        class TimeoutWS(BatchWS):
            async def update_entity_registry(
                self, entity_id: str, **changes: Any
            ) -> dict[str, Any]:
                if entity_id == "light.a":
                    raise TimeoutError("slow")
                return await super().update_entity_registry(entity_id, **changes)

        ws = TimeoutWS()
        result = await ha_assign_entity_area(
            _ctx(ws), ["light.a", "light.c"], "hall", dry_run=False
        )
        assert "1 applied, 0 unchanged, 1 failed" in result
        assert [c[1]["entity_id"] for c in ws.write_calls] == ["light.c"]

    async def test_unknown_label_in_remove_refuses_whole_batch(self) -> None:
        ws = BatchWS()
        result = await ha_update_entity_labels(
            _ctx(ws), ["light.a", "light.b"], remove=["ghost"], dry_run=False
        )
        assert "Refused" in result and "`ghost`" in result
        assert ws.write_calls == []


class TestRound2:
    async def test_every_target_gets_a_line_in_preview_and_apply(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
        ctx = _ctx(BatchWS())
        await ha_disable_entity(ctx, ["light.a", "light.b"])
        msgs = [r.getMessage() for r in _audit_records(caplog)]
        assert sum("entity='light." in m and "dry_run=True" in m for m in msgs) == 2
        assert any("(unchanged)" in m for m in msgs)
        caplog.clear()
        await ha_disable_entity(ctx, ["light.a", "light.b"], dry_run=False)
        msgs = [r.getMessage() for r in _audit_records(caplog)]
        assert sum("entity='light." in m for m in msgs) == 2
        assert "targets=2 applied=1 failed=0 dry_run=False" in msgs[-1]

    async def test_refused_batch_logs_summary(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
        await ha_disable_entity(_ctx(BatchWS()), ["light.a", "light.nope"])
        msgs = [r.getMessage() for r in _audit_records(caplog)]
        assert any("targets=2 applied=0 failed=0 dry_run=True REFUSED" in m for m in msgs)

    async def test_malformed_or_duplicate_ids_refused(self) -> None:
        ws = BatchWS()
        for ids in (["light.a", ""], ["light.a", "light.a"], ["light.a", 3]):
            result = await ha_disable_entity(_ctx(ws), ids)  # type: ignore[arg-type]
            assert result.startswith("Error")
        assert ws.calls == []

    async def test_device_write_failure_recorded(self) -> None:
        ws = BatchWS(fail=("d1",))
        result = await ha_assign_device_area(_ctx(ws), ["d1", "d2"], "kitchen", dry_run=False)
        assert "1 applied, 0 unchanged, 1 failed" in result
        assert [c[1]["device_id"] for c in ws.write_calls] == ["d1", "d2"]

    async def test_registry_read_failure_is_clean(self, caplog: pytest.LogCaptureFixture) -> None:
        class DownWS(BatchWS):
            async def list_entity_registry(self) -> list[dict[str, Any]]:
                raise TimeoutError("down")

            async def list_label_registry(self) -> list[dict[str, Any]]:
                raise TimeoutError("down")

        caplog.set_level(logging.INFO, logger="homeassistant_mcp.audit")
        ctx = _ctx(DownWS())
        assert "Error reading entity registry" in await ha_disable_entity(
            ctx, ["light.a", "light.b"]
        )
        result = await ha_update_entity_labels(ctx, ["light.a", "light.b"], add=["x"])
        assert "Error reading label registry" in result
        assert sum("applied=0 failed=0" in r.getMessage() for r in _audit_records(caplog)) == 2
