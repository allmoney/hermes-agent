"""DEC25_DISPATCH_MARK: «восстановлено» != «взято в работу».

Живой дефект 25.12: mark_started звался только из restore_into_runner и
carryover-replay, поэтому метку «начата» получал каждый элемент, поднятый при
рестарте (02:11:12 — 121 запись разом), а реальное взятие ходом не отмечалось
никогда. Панель показывала 121 🔒 из 123 незавершённых.
"""
import importlib
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture()
def spool(tmp_path, monkeypatch):
    mod = importlib.import_module("gateway.queued_prompt_spool")
    monkeypatch.setattr(mod, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(mod, "_audit_path", lambda: tmp_path / "audit.jsonl")
    monkeypatch.setattr(mod, "_LOCK", __import__("threading").RLock())
    monkeypatch.setattr(mod, "_started", set())
    return mod


def _enqueue(mod, text="задача"):
    return mod.enqueue(
        session_key="agent:main:telegram:dm:1",
        text=text,
        source={"chat_id": "1", "platform": "telegram"},
    )


def _item(mod, item_id):
    for item in mod._read():
        if str(item["id"]) == str(item_id):
            return item
    raise AssertionError("item not found")


def test_restore_marks_restored_not_started(spool):
    """Восстановление не должно выглядеть как «в работе»."""
    item_id = _enqueue(spool)
    assert spool.mark_restored(item_id) is True
    meta = _item(spool, item_id)["metadata"]
    assert meta.get("restored_at")
    assert "queue_started_at" not in meta


def test_dispatch_marks_started(spool):
    """Реальное взятие ходом ставит queue_started_at."""
    item_id = _enqueue(spool)
    assert spool.mark_dispatched(item_id) is True
    meta = _item(spool, item_id)["metadata"]
    assert meta.get("queue_started_at")
    assert "restored_at" not in meta


def test_dispatch_is_idempotent(spool):
    """Повторное взятие не двигает timestamp."""
    item_id = _enqueue(spool)
    spool.mark_dispatched(item_id)
    first = _item(spool, item_id)["metadata"]["queue_started_at"]
    assert spool.mark_dispatched(item_id) is False
    assert _item(spool, item_id)["metadata"]["queue_started_at"] == first


def test_restore_then_dispatch_both_present(spool):
    """Подъём и взятие — два независимых факта."""
    item_id = _enqueue(spool)
    spool.mark_restored(item_id)
    spool.mark_dispatched(item_id)
    meta = _item(spool, item_id)["metadata"]
    assert meta.get("restored_at") and meta.get("queue_started_at")


def test_mark_dispatched_ignores_unknown_id(spool):
    _enqueue(spool)
    assert spool.mark_dispatched("нет-такого") is False


def test_mark_dispatched_ignores_none(spool):
    assert spool.mark_dispatched(None) is False


def test_clear_started_removes_dispatch_mark(spool):
    """Провал хода снимает «в работе», чтобы элемент вернулся в «ожидает»."""
    item_id = _enqueue(spool)
    spool.mark_dispatched(item_id)
    assert spool.clear_started(item_id, reason="turn_aborted") is True
    assert "queue_started_at" not in _item(spool, item_id)["metadata"]


def test_restored_at_survives_clear_started(spool):
    """Снятие «в работе» не стирает факт восстановления."""
    item_id = _enqueue(spool)
    spool.mark_restored(item_id)
    spool.mark_dispatched(item_id)
    spool.clear_started(item_id, reason="turn_aborted")
    meta = _item(spool, item_id)["metadata"]
    assert meta.get("restored_at")
    assert "queue_started_at" not in meta


def test_pending_items_with_restored_only_are_reconcilable(spool, monkeypatch):
    """Гейт сверки не должен глушиться по restored_at.

    Раньше сверка глушилась durable-меткой «начата», которую ставил restore —
    то есть по факту «поднят после рестарта». Теперь сигнал in-flight идёт из
    процессного _started, а restored_at на сверку не влияет.
    """
    item_id = _enqueue(spool)
    spool.mark_restored(item_id)
    meta = _item(spool, item_id)["metadata"]
    assert meta.get("restored_at")
    assert "queue_started_at" not in meta
