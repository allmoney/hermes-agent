"""DEC10: a settled spool row must not be restored again."""

import json
import time
from types import SimpleNamespace

import gateway.queued_prompt_spool as spool


def _write(tmp_path, item):
    p = tmp_path / "queued_prompts.json"
    p.write_text(json.dumps([item]), encoding="utf-8")
    spool._path = lambda: p
    spool._started.clear()
    return p


def _item(age_s, pmid="199879"):
    return {
        "id": "54926d21e8324ba9a170b17de69ec024",
        "session_key": "agent:main:telegram:dm:210540672",
        "text": "task",
        "source": {
            "platform": "telegram", "chat_id": "210540672",
            "chat_type": "dm", "user_id": "1", "thread_id": None,
            "message_id": pmid,
        },
        "metadata": {"queue_reply_anchor": pmid},
        "created_at": time.time() - age_s,
        "platform_message_id": pmid,
    }


class _DB:
    def __init__(self, known):
        self.known = known

    def has_platform_message_id(self, session_id, pmid):
        return str(pmid) in self.known

    def has_answer_for_platform_message_id(self, session_id, pmid):
        # DEC11_ANSWER_PROOF_SETTLE: the restore probe now requires a real
        # answer, not just the accepted user row. This fixture models rows
        # that WERE answered, so both probes agree.
        return str(pmid) in self.known


def _runner(known):
    injected = []
    runner = SimpleNamespace(
        session_store=SimpleNamespace(
            lookup_by_session_key=lambda key: SimpleNamespace(session_id="s1")
        ),
        _session_db=_DB(known),
        _adapter_for_source=lambda src: object(),
        _enqueue_fifo=lambda key, event, adapter: injected.append(event),
    )
    return runner, injected


def test_old_settled_row_is_not_restored(tmp_path):
    _write(tmp_path, _item(3600))
    runner, injected = _runner({"199879"})
    assert spool.restore_into_runner(runner) == 0
    assert injected == []
    assert spool.is_served("54926d21e8324ba9a170b17de69ec024") is True


def test_fresh_row_still_restored(tmp_path):
    _write(tmp_path, _item(30))
    runner, injected = _runner({"199879"})
    assert spool.restore_into_runner(runner) == 1
    assert len(injected) == 1


def test_row_without_transcript_answer_is_restored(tmp_path):
    _write(tmp_path, _item(3600))
    runner, injected = _runner(set())
    assert spool.restore_into_runner(runner) == 1
    assert len(injected) == 1
