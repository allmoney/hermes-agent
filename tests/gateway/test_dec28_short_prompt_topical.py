"""dec28: короткий промпт («Чини», «доделай») не должен вечно висеть «начата».

Живой замер 28.12: 74 незакрытых пункта /q, из них 28 с ≤1 отличительным
токеном; за сутки 1335 отказов ``reconcile_skipped: off_topic_answer`` на
4 id («доделай», «коммить», «доделай всё, что осталось», «ты задачу если не
доделал - доделай»). Причина — ``_topical_overlap`` требует, чтобы в ответе
встретился отличительный токен промпта; у короткого промпта такой токен
один (или ноль), и требование превращается в вечный отказ.

Правка: ``_topical_gate_vacuous(prompt)`` — при ≤1 отличительном токене
overlap ничего не доказывает, ответ признаётся по факту (остальные гейты
reconcile — stub / progressive / boundary / один-ответ-одна-задача — живы).

Плюс: ``mark_served`` снимает ``queue_started_at`` — закрытая запись больше
не рисуется как 🔒 «начата».
"""

from __future__ import annotations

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
    monkeypatch.setattr(spool, "_in_flight", set())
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


def _item(item_id):
    return next(x for x in spool._read() if x["id"] == item_id)


def test_short_prompts_are_vacuously_topical():
    assert spool._topical_gate_vacuous("Чини") is True
    assert spool._topical_gate_vacuous("доделай") is True
    assert spool._topical_gate_vacuous("коммить") is True
    assert spool._topical_gate_vacuous("делай а+б") is True
    # Длинный промпт с двумя и более отличительными токенами — гейт остаётся.
    assert spool._topical_gate_vacuous(
        "почини reconcile в queued_prompt_spool"
    ) is False


def test_short_prompt_closed_by_fact_when_overlap_impossible(ledger, transcript):
    item_id = spool.enqueue(
        session_key=SESSION,
        text="Чини",
        source={"platform": "telegram", "chat_id": "999"},
    )
    _add(transcript, "user", "Чини")
    # Ответ не содержит слова «чини» — старый гейт отказал бы навсегда.
    _add(transcript, "assistant", "Готово: правка внесена, тесты зелёные.", "stop")

    done = spool.reconcile_delivered(SESSION, force=True, min_age_s=0.0)

    assert done == 1
    item = _item(item_id)
    assert item.get("served_at")
    assert item.get("served_reason") == "reconciled_delivered_transcript"


def test_long_prompt_off_topic_still_skipped(ledger, transcript):
    item_id = spool.enqueue(
        session_key=SESSION,
        text="почини reconcile в queued_prompt_spool",
        source={"platform": "telegram", "chat_id": "999"},
    )
    _add(transcript, "user", "почини reconcile в queued_prompt_spool")
    _add(transcript, "assistant", "Отчёт по другому вопросу: погода в Москве.", "stop")

    done = spool.reconcile_delivered(SESSION, force=True, min_age_s=0.0)

    assert done == 0
    assert not _item(item_id).get("served_at")


def test_mark_served_clears_started_mark(ledger, transcript):
    item_id = spool.enqueue(
        session_key=SESSION,
        text="доделай",
        source={"platform": "telegram", "chat_id": "999"},
    )
    assert spool.mark_started(item_id) is True
    assert _item(item_id)["metadata"]["queue_started_at"]

    assert spool.mark_served(item_id, reason="delivered_anomalous_exit") is True

    item = _item(item_id)
    assert item.get("served_at")
    assert "queue_started_at" not in (item.get("metadata") or {})


def test_short_prompt_still_requires_real_answer(ledger, transcript):
    """Короткий промпт не открывает дверь заглушкам."""
    item_id = spool.enqueue(
        session_key=SESSION,
        text="доделай",
        source={"platform": "telegram", "chat_id": "999"},
    )
    _add(transcript, "user", "доделай")
    _add(transcript, "assistant", "Operation interrupted: waiting for model response", "stop")

    done = spool.reconcile_delivered(SESSION, force=True, min_age_s=0.0)

    assert done == 0
    assert not _item(item_id).get("served_at")


def test_short_prompt_replying_to_counts_as_continuation():
    """[Replying to: …] после ответа — продолжение для однотокенного промпта."""
    from gateway import queued_prompt_spool as spool

    assert spool._user_message_continues_task(
        "доделай", "[Replying to: \"что-то ещё\"]\n\nспасибо, дальше"
    ) is True
    # длинный промпт без пересечения по-прежнему «не эта задача»
    assert spool._user_message_continues_task(
        "почини reconcile в queued_prompt_spool",
        "[Replying to: \"другое\"]\n\nдавай про другое",
    ) is False


def test_instruction_verbs_are_not_topical_tokens(spool=None):
    """DEC28: «доделай/продолжай/коммить» — не тема задачи (2-й живой случай)."""
    from gateway import queued_prompt_spool as s

    assert s._reconcile_tokens("ты задачу если не доделал - доделай") == set()
    assert s._topical_gate_vacuous("ты задачу если не доделал - доделай") is True
    assert s._reconcile_tokens("почини reconcile в queued_prompt_spool")
