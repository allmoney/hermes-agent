"""DEC11: settle очереди только при доказанном ОТВЕТЕ, а не при приёме.

Регресс (dec11 04:57): после рестарта 8 задач в очереди обнулились. Restore
помечал элемент ``pmid_in_transcript`` через ``has_platform_message_id()``, а
этот метод матчит ЛЮБУЮ строку с id — включая user-строку, которую gateway
пишет сразу при приёме сообщения. Итог: вся очередь считалась отвеченной до
первого ответа.

Фикс: ``has_answer_for_platform_message_id()`` требует assistant-строку строго
позже user-строки с этим pmid.
"""

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import gateway.queued_prompt_spool as spool
from hermes_state import SessionDB


def _db(tmp_path):
    db = SessionDB(Path(tmp_path) / "state.db")
    db._conn.execute("PRAGMA foreign_keys=OFF")
    db._conn.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, "
        "content TEXT, timestamp REAL, platform_message_id TEXT)"
    )
    db._conn.commit()
    return db


def _row(db, role, pmid, ts):
    db._conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, platform_message_id) "
        "VALUES (?,?,?,?,?)",
        ("sess-1", role, role, ts, pmid),
    )
    db._conn.commit()


def test_user_row_alone_is_not_an_answer(tmp_path):
    """Приём сообщения — не ответ: без assistant-строки settle запрещён."""
    db = _db(tmp_path)
    _row(db, "user", "200465", 1000.0)
    assert db.has_platform_message_id("sess-1", "200465") is True   # старая семантика
    assert db.has_answer_for_platform_message_id("sess-1", "200465") is False


def test_assistant_after_user_is_an_answer(tmp_path):
    db = _db(tmp_path)
    _row(db, "user", "200468", 1000.0)
    _row(db, "assistant", None, 1001.0)
    assert db.has_answer_for_platform_message_id("sess-1", "200468") is True


def test_assistant_before_user_is_not_an_answer(tmp_path):
    """Ответ на предыдущую задачу не закрывает новую."""
    db = _db(tmp_path)
    _row(db, "assistant", None, 900.0)
    _row(db, "user", "200470", 1000.0)
    assert db.has_answer_for_platform_message_id("sess-1", "200470") is False


def _spool_item(tmp_path, pmid="200473"):
    p = tmp_path / "queued_prompts.json"
    p.write_text(json.dumps([{
        "id": "spoolitem0000000000000000000001",
        "session_key": "agent:main:telegram:dm:210540672",
        "text": "задача",
        "source": {
            "platform": "telegram", "chat_id": "210540672", "chat_type": "dm",
            "user_id": "1", "thread_id": None, "message_id": pmid,
        },
        "metadata": {"queue_reply_anchor": pmid},
        "platform_message_id": pmid,
        "created_at": time.time() - 3600,
    }]), encoding="utf-8")
    spool._path = lambda: p
    spool._started.clear()
    return p


def _runner(db):
    runner = SimpleNamespace()
    runner.session_store = SimpleNamespace(
        lookup_by_session_key=lambda key: SimpleNamespace(session_id="sess-1")
    )
    runner._session_db = db
    runner._adapter_for_source = lambda source: SimpleNamespace(name="telegram")
    return runner


def test_restore_keeps_item_when_only_user_row_exists(tmp_path):
    """pmid есть в транскрипте только как user-строка → задача НЕ закрывается."""
    p = _spool_item(tmp_path)
    db = _db(tmp_path)
    _row(db, "user", "200473", time.time() - 3500)

    spool.restore_into_runner(_runner(db))

    item = json.loads(p.read_text(encoding="utf-8"))[0]
    assert not item.get("served_reason")


def test_restore_settles_item_when_answer_exists(tmp_path):
    p = _spool_item(tmp_path)
    db = _db(tmp_path)
    _row(db, "user", "200473", time.time() - 3500)
    _row(db, "assistant", None, time.time() - 3400)

    spool.restore_into_runner(_runner(db))

    item = json.loads(p.read_text(encoding="utf-8"))[0]
    assert item.get("served_reason") == "pmid_in_transcript"


# --- DEC11_ASYNC_PROBE_UNWRAP -------------------------------------------------
# Живой runner._session_db — это AsyncSessionDB: __getattr__ отдаёт async
# _offloaded, синхронный вызов возвращает корутину, bool(корутина) == True.
# Именно это пометило 13 из 13 элементов как отвеченные в 06:31.

def test_answer_probe_returns_false_for_async_proxy(tmp_path):
    from hermes_state import AsyncSessionDB

    db = _db(tmp_path)
    _row(db, "user", "200476", time.time() - 3500)

    hit, name = spool._answer_probe(AsyncSessionDB(db), "sess-1", "200476")

    assert hit is False
    assert name == "has_answer_for_platform_message_id"


def test_answer_probe_sync_db_reports_real_answer(tmp_path):
    db = _db(tmp_path)
    _row(db, "user", "200478", time.time() - 3500)
    _row(db, "assistant", None, time.time() - 3400)

    assert spool._answer_probe(db, "sess-1", "200478")[0] is True


def test_restore_keeps_item_with_async_db(tmp_path):
    """Регресс 06:31: асинхронный прокси не должен оседать очередь."""
    from hermes_state import AsyncSessionDB

    p = _spool_item(tmp_path, pmid="200481")
    db = _db(tmp_path)
    _row(db, "user", "200481", time.time() - 3500)

    spool.restore_into_runner(_runner(AsyncSessionDB(db)))

    item = json.loads(p.read_text(encoding="utf-8"))[0]
    assert not item.get("served_reason")
