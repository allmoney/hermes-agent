#!/usr/bin/env python3
"""dec12: уже отвеченный элемент очереди не должен восстанавливаться.

Живые факты
-----------
Один и тот же ответ уходил в чат четыре раза: элемент `ccdaeaf3…` исполнялся
07:36, 12:35, 17:31, после ребута всплыл как `c1aafdc6…` и сработал 04:44.
Причина: платформенный pmid не доезжает до assistant-row (0 из 6177 на dec12),
поэтому `has_answer_for_platform_message_id` не находит ответ, элемент не
получает `served_at`, и `restore_into_runner` инжектит его после каждого старта.

Контракт DEC12_ANSWERED_TEXT_SETTLE: текст вопроса — стабильный ключ. Если
user-строка с этим текстом уже имеет assistant-ответ после себя, элемент
помечается served и НЕ инжектится. Fallback для пустого текста — последняя
строка сессии assistant позже создания элемента.
"""
from __future__ import annotations

import importlib
import json
import pathlib
import sys
import time
from types import SimpleNamespace

import pytest

import hermes_constants

LIVE_HOME = pathlib.Path("/root/.hermes")
LIVE_GUARDED = (
    LIVE_HOME / "queued_prompts.json",
    LIVE_HOME / "queued_prompts.audit.jsonl",
)


@pytest.fixture(autouse=True)
def _no_production_writes():
    before = {}
    for p in LIVE_GUARDED:
        try:
            before[p] = (p.stat().st_mtime_ns, p.stat().st_size)
        except OSError:
            before[p] = None
    yield
    changed = []
    for p in LIVE_GUARDED:
        try:
            after = (p.stat().st_mtime_ns, p.stat().st_size)
        except OSError:
            after = None
        if after != before[p]:
            changed.append(str(p))
    assert not changed, "TEST LEAKED INTO PRODUCTION QUEUE STATE: %s" % changed


def _spool(tmp_path, monkeypatch):
    """Real spool module with its ledger path redirected to a sandbox.

    Раньше здесь делался ``sys.modules.pop`` + reimport: модуль оставался
    подменённым для соседних тестов, и ``test_sep20_split_tail_rescue.py``
    падал (2 failed), если шёл после этого файла. Подменяем только ``_path`` —
    поведение модуля и его глобальные реестры не трогаются.
    """
    from gateway import queued_prompt_spool as mod

    ledger = tmp_path / "queued_prompts.json"
    monkeypatch.setattr(mod, "_path", lambda: ledger, raising=True)
    mod._started.clear()
    return mod


class _Adapter:
    pass


class _Store:
    def lookup_by_session_key(self, session_key):
        return SimpleNamespace(session_id="sess-dec12")


class _DB:
    """Raw SessionDB double: pmid-probe blind; text/tail probes controlled."""

    def __init__(self, *, answered_text=False, role="user", tail_ts=0.0):
        self.answered_text = answered_text
        self.role = role
        self.tail_ts = tail_ts
        self.text_calls = []

    def has_answer_for_platform_message_id(self, session_id, platform_message_id):
        return False

    def has_answer_for_user_text(self, session_id, text, after_ts=0.0):
        self.text_calls.append((session_id, text, after_ts))
        return self.answered_text

    def last_message_role(self, session_id):
        return self.role, self.tail_ts


class _Runner:
    def __init__(self, db):
        self.events = []
        self.session_store = _Store()
        self._session_db = db

    def _adapter_for_source(self, source):
        return _Adapter()

    def _enqueue_fifo(self, session_key, event, adapter):
        self.events.append((session_key, event))


def _item(created_at: float, text: str = "вопрос, на который уже ответили") -> dict:
    return {
        "id": "dec12-queue-item",
        "session_key": "telegram:210540672",
        "text": text,
        "source": {
            "platform": "telegram",
            "chat_id": "210540672",
            "user_id": "210540672",
            "message_id": "200804",
        },
        "metadata": {"queue_reply_anchor": "200804"},
        "created_at": created_at,
    }


def _write_ledger(tmp_path, item) -> None:
    (tmp_path / "queued_prompts.json").write_text(
        json.dumps([item], ensure_ascii=False), encoding="utf-8"
    )


def _ledger(tmp_path) -> list[dict]:
    return json.loads((tmp_path / "queued_prompts.json").read_text(encoding="utf-8"))


def test_answered_text_is_marked_served_not_restored(tmp_path, monkeypatch):
    mod = _spool(tmp_path, monkeypatch)
    created = time.time() - 3600
    _write_ledger(tmp_path, _item(created))
    db = _DB(answered_text=True, role="user", tail_ts=created + 60)  # user последний
    runner = _Runner(db)

    restored = mod.restore_into_runner(runner, "telegram:210540672")

    assert restored == 0, "отвеченный элемент не должен инжектиться"
    assert runner.events == []
    assert db.text_calls and db.text_calls[0][1] == "вопрос, на который уже ответили"
    rows = _ledger(tmp_path)
    assert rows and rows[0].get("served_at"), rows
    assert rows[0].get("served_reason") == "answered_text", rows[0]


def test_unanswered_text_still_restores(tmp_path, monkeypatch):
    mod = _spool(tmp_path, monkeypatch)
    created = time.time() - 3600
    _write_ledger(tmp_path, _item(created))
    runner = _Runner(_DB(answered_text=False, role="user", tail_ts=created + 60))

    restored = mod.restore_into_runner(runner, "telegram:210540672")

    assert restored == 1, "неотвеченный элемент обязан восстановиться"
    assert len(runner.events) == 1
    assert not _ledger(tmp_path)[0].get("served_at")


def test_empty_text_does_not_settle_on_tail(tmp_path, monkeypatch):
    """DEC12_NO_TAIL_FALLBACK: пустой текст + последний ход assistant ≠ ответ.

    Живой урок 05:23 12.12: fallback по хвосту сессии закрыл все 8 накопленных
    элементов скопом — включая неотвеченные («я переткнул 3 устройства…»).
    «Последний ход assistant» ничего не говорит о конкретном вопросе, поэтому
    элемент без текста ОБЯЗАН восстановиться (fail-closed, работа не теряется).
    """
    mod = _spool(tmp_path, monkeypatch)
    created = time.time() - 3600
    _write_ledger(tmp_path, _item(created, text=""))
    runner = _Runner(_DB(answered_text=False, role="assistant", tail_ts=created + 60))

    assert mod.restore_into_runner(runner, "telegram:210540672") == 1
    assert len(runner.events) == 1
    assert not _ledger(tmp_path)[0].get("served_at")


def test_assistant_before_item_does_not_settle(tmp_path, monkeypatch):
    """Ответ был ДО элемента — значит на этот элемент ещё не отвечали."""
    mod = _spool(tmp_path, monkeypatch)
    created = time.time() - 3600
    _write_ledger(tmp_path, _item(created, text=""))
    runner = _Runner(_DB(answered_text=False, role="assistant", tail_ts=created - 300))

    assert mod.restore_into_runner(runner, "telegram:210540672") == 1
    assert len(runner.events) == 1
