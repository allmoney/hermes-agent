"""JAN01_TAIL_DEDUPE: повторная запись того же хвоста не плодит дубли.

Живой замер 01.01: 2 348 554 из 3 231 664 строк state.db — точные дубли
(72.5 %): после компакции/перезагрузки истории список сообщений пересобирается
(новые dict-объекты, `_db_persisted` снят), identity-скан не находит префикс и
весь хвост уходит в `append_messages_batch` как «новые».

Контракт: `_drop_tail_duplicates` режет точные копии assistant/tool-строк,
которые уже есть в хвосте сессии; user-строки не трогает (повтор «делай»).
"""
from __future__ import annotations

import pytest

from hermes_state import SessionDB


@pytest.fixture()
def db(tmp_path):
    d = SessionDB(db_path=tmp_path / "state.db")
    d.create_session("sess-dedupe", source="cli")
    yield d
    d.close()


def _turn():
    return [
        {"role": "user", "content": "вопрос"},
        {
            "role": "assistant",
            "content": "сейчас проверю",
            "tool_calls": [{"id": "call_1", "name": "terminal", "arguments": "{}"}],
        },
        {"role": "tool", "content": "вывод", "tool_name": "terminal", "tool_call_id": "call_1"},
        {"role": "assistant", "content": "ответ"},
    ]


def _count(db) -> int:
    return db._conn.execute("SELECT count(*) FROM messages").fetchone()[0]


def test_replayed_tail_is_not_inserted_twice(db):
    first = db.append_messages_batch("sess-dedupe", _turn())
    assert first == 4
    before = _count(db)

    second = db.append_messages_batch("sess-dedupe", _turn())
    assert second == 0
    assert _count(db) == before


def test_new_rows_still_append(db):
    db.append_messages_batch("sess-dedupe", _turn())
    fresh = [
        {"role": "user", "content": "ещё вопрос"},
        {"role": "assistant", "content": "другой ответ"},
    ]
    assert db.append_messages_batch("sess-dedupe", fresh) == 2


def test_repeated_user_message_is_kept(db):
    """«делай» дважды — легитимный повтор, user-строки не дедупятся."""
    for _ in range(2):
        db.append_messages_batch("sess-dedupe", [{"role": "user", "content": "делай"}])
    rows = db._conn.execute(
        "SELECT count(*) FROM messages WHERE role='user' AND content='делай'"
    ).fetchone()[0]
    assert rows == 2


def test_partial_tail_replay_keeps_only_new_tail(db):
    """Хвост переписан частично: старые копии режутся, новые строки пишутся."""
    db.append_messages_batch("sess-dedupe", _turn())
    mixed = _turn()[1:] + [{"role": "assistant", "content": "новое"}]
    assert db.append_messages_batch("sess-dedupe", mixed) == 1
