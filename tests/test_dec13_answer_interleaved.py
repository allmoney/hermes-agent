"""HANDOFF_PATCH_DEC13_ANSWER_INTERLEAVED: stop-ответ ПОСЛЕ вопроса не всегда ответ НА него."""

import pytest

from hermes_state import SessionDB

SID = "sess-dec13"


@pytest.fixture()
def db(tmp_path):
    d = SessionDB(db_path=tmp_path / "s.db")
    d.create_session(SID, source="cli")
    yield d
    d.close()


def _u(db, text, ts):
    db.append_message(SID, "user", text, timestamp=ts)


def _a(db, text, ts, finish="stop"):
    db.append_message(SID, "assistant", text, finish_reason=finish, timestamp=ts)


def test_answer_right_after_question_counts(db):
    _u(db, "task A", 100.0)
    _a(db, "done A", 110.0)
    assert db.has_answer_for_user_text(SID, "task A", 90.0) is True


def test_interleaved_user_row_breaks_attribution(db):
    # Живой дефект dec13: задача A в 09:44:50, между ней и stop-ответом
    # легли пять user-строк других задач → ответ был не на A.
    _u(db, "task A", 100.0)
    _u(db, "task B", 105.0)
    _a(db, "answer to B", 120.0)
    assert db.has_answer_for_user_text(SID, "task A", 90.0) is False


def test_tool_call_row_is_not_an_answer(db):
    _u(db, "task A", 100.0)
    _a(db, "working", 110.0, finish="tool_calls")
    assert db.has_answer_for_user_text(SID, "task A", 90.0) is False


def test_answer_before_the_next_user_row_still_counts(db):
    _u(db, "task A", 100.0)
    _a(db, "done A", 110.0)
    _u(db, "task B", 120.0)
    assert db.has_answer_for_user_text(SID, "task A", 90.0) is True
