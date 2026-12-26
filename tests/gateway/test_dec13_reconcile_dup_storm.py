"""dec13: duplicate-answer retry storm must not pin a /q item forever.

Root cause observed live: the queue re-injected an unanswered prompt several
times; each attempt produced a byte-identical answer, and the reconciler's
``duplicate_answers_retry_storm`` guard then refused to ack the item forever.
Result: /q showed items "started but never finished" although the user had
received the answer and continued the conversation (3, 9 and 5 identical
copies were found in the transcript).

Fix: duplicates still fail closed when the conversation went silent after the
last copy (delivery unproven), but if a later user message exists, the dialogue
continued -> delivery is proven and the item is settled with its own reason.
"""

# DEC13_RECONCILE_DUP_STORM_CONTINUATION
# clear_started

from __future__ import annotations

import json
import sqlite3

import pytest

from gateway import queued_prompt_spool as spool


SESSION = "agent:main:telegram:dm:999"


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "queued_prompts.json"
    monkeypatch.setattr(spool, "_path", lambda: path)
    monkeypatch.setattr(spool, "_audit_path", lambda: tmp_path / "audit.jsonl")
    monkeypatch.setattr(spool, "_LOCK", __import__("threading").RLock())
    monkeypatch.setattr(spool, "_started", set())
    return path


@pytest.fixture()
def transcript(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " session_id TEXT, role TEXT, content TEXT, finish_reason TEXT)"
    )
    con.commit()
    con.close()

    import hermes_constants
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(spool, "RECONCILE_MIN_AGE_S", 0.0, raising=False)
    monkeypatch.setattr(spool, "RECONCILE_THROTTLE_S", 0.0, raising=False)
    monkeypatch.setattr(spool, "RECONCILE_WINDOW_ROWS", 10_000, raising=False)
    return db


def _add(db, role, content, finish_reason=None):
    con = sqlite3.connect(db)
    cur = con.execute(
        "INSERT INTO messages (session_id, role, content, finish_reason) VALUES (?,?,?,?)",
        (SESSION, role, content, finish_reason),
    )
    con.commit()
    new_id = cur.lastrowid
    con.close()
    return new_id


def _enqueue():
    return spool.enqueue(
        session_key=SESSION,
        text="почини reconcile в queued_prompt_spool",
        source={"platform": "telegram", "chat_id": "999"},
    )


def _item(item_id):
    return next(x for x in spool._read() if x["id"] == item_id)


def test_duplicate_storm_with_later_user_message_is_settled(ledger, transcript):
    item_id = _enqueue()
    _add(transcript, "user", "почини reconcile в queued_prompt_spool")
    answer = "Reconcile в queued_prompt_spool починен: элемент больше не держится вечно."
    _add(transcript, "assistant", answer, "stop")
    _add(transcript, "assistant", answer, "stop")   # retry-storm copy
    _add(transcript, "assistant", answer, "stop")   # retry-storm copy
    # The user answered the delivered reply -> delivery is proven.
    _add(transcript, "user", "спасибо")

    done = spool.reconcile_delivered(SESSION, force=True, min_age_s=0.0)

    assert done == 1
    item = _item(item_id)
    assert item["served_at"]
    assert "retry_storm" in str(item.get("served_reason") or "")


def test_duplicate_storm_without_continuation_stays_pending(ledger, transcript):
    item_id = _enqueue()
    _add(transcript, "user", "почини reconcile в queued_prompt_spool")
    answer = "Reconcile в queued_prompt_spool починен: элемент больше не держится вечно."
    _add(transcript, "assistant", answer, "stop")
    _add(transcript, "assistant", answer, "stop")
    _add(transcript, "assistant", answer, "stop")
    # Silence after the last copy: delivery unproven -> fail closed.

    done = spool.reconcile_delivered(SESSION, force=True, min_age_s=0.0)

    assert done == 0
    assert not _item(item_id).get("served_at")


def test_clear_started_returns_item_to_waiting(ledger, transcript):
    item_id = _enqueue()
    assert spool.mark_started(item_id) is True
    assert _item(item_id)["metadata"]["queue_started_at"]

    assert spool.clear_started(item_id, reason="provider_retry") is True

    item = _item(item_id)
    assert "queue_started_at" not in item["metadata"]
    assert item["metadata"]["requeue_count"] == 1
    assert item["metadata"]["last_retry_reason"] == "provider_retry"
    assert not item.get("served_at")

    # Idempotent: a second reset must not inflate the attempt counter.
    assert spool.clear_started(item_id, reason="provider_retry") is False
    assert _item(item_id)["metadata"]["requeue_count"] == 1


def test_generic_tokens_do_not_prove_topical_overlap():
    # Live dec13: the same 4012-char "who produced the garbage" block contained
    # модель/ключ/пул/очередь and matched five unrelated tasks.
    assert not spool._topical_overlap(
        "неверно пишет значение II у ключа 154",
        "Модель, ключ, пул, очередь, задача — всё проверено.",
    )
    assert spool._topical_overlap(
        "почини reconcile в queued_prompt_spool",
        "Reconcile в queued_prompt_spool починен.",
    )


def test_reopen_clears_false_served_mark(ledger, transcript):
    item_id = _enqueue()
    spool.mark_served(item_id, reason="manual_verified_delivery_dec13")
    assert _item(item_id).get("served_at")

    assert spool.reopen(item_id, reason="off_topic_repeated_answer") is True

    item = _item(item_id)
    assert not item.get("served_at")
    assert "served_reason" not in item
    assert item["metadata"]["previous_served_reason"] == "manual_verified_delivery_dec13"
    assert item["metadata"]["reopen_reason"] == "off_topic_repeated_answer"
    # Idempotent: no second reopen of an already-pending item.
    assert spool.reopen(item_id, reason="again") is False
