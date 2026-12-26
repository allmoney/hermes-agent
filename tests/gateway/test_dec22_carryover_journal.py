"""dec22: /q tasks lost across a gateway crash mid-carry-over.

2026-12-21 11:01:36 UTC: gateway.shutdown_watchdog killed the gateway with exit
75 BETWEEN take_session() and requeue_items().  Audit for that burst: 64
carried_over, 0 carried_back — 64 durable /q tasks left the ledger and nothing
put them back.  Root cause of the kill: _audit() read the whole 5.3 MB audit
file, rewrote it (mkstemp+fsync+os.replace) on EVERY event, so 643 carry-over
events meant gigabytes of writes inside the event loop and the liveness
watchdog fired.

Three guards under test:
  DEC22_AUDIT_APPEND          — audit append is O(1), never rewrites the file
  DEC22_CARRYOVER_JOURNAL     — a crash between take and requeue is replayable
  DEC22_JANITOR_NO_AGED_GUESS — covered in test_spool_janitor_* (scripts repo)
"""

import json
import os

import pytest

from gateway import queued_prompt_spool as spool
from gateway.config import Platform


SESSION_KEY = "agent:main:telegram:dm:210540672"


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    return tmp_path


def _src(message_id=None):
    s = {"platform": "telegram", "chat_id": "210540672"}
    if message_id is not None:
        s["message_id"] = str(message_id)
    return s


def _audit_events(tmp_path, name="queued_prompts.audit.jsonl"):
    path = tmp_path / name
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_audit_append_is_o1_and_never_rewrites_the_file(ledger):
    """The 21.12 kill: audit rewrite per event made carry-over O(n^2)."""
    p = spool.enqueue(session_key=SESSION_KEY, text="a", source=_src(1))
    spool.enqueue(session_key=SESSION_KEY, text="b", source=_src(2))

    audit = ledger / "queued_prompts.audit.jsonl"
    assert audit.exists()
    ino_before = audit.stat().st_ino
    size_before = audit.stat().st_size

    for _ in range(50):
        spool.ack(p)

    st = audit.stat()
    # Same inode: appended in place, not replaced via mkstemp+os.replace.
    assert st.st_ino == ino_before
    assert st.st_size > size_before
    # Every event is its own line and the file still parses.
    events = _audit_events(ledger)
    assert all("event" in e for e in events)
    assert len(events) >= 50


def test_take_session_writes_carryover_journal(ledger):
    ids = [spool.enqueue(session_key=SESSION_KEY, text=f"t{n}", source=_src(n)) for n in range(2)]
    moved = spool.take_session(SESSION_KEY, reason="session_reset")

    journal = ledger / "queued_prompts.json.carryover_pending.json"
    assert journal.exists(), "take_session must leave a replayable journal"
    payload = json.loads(journal.read_text(encoding="utf-8"))
    assert payload["session_key"] == SESSION_KEY
    assert sorted(payload["ids"]) == sorted(ids)
    assert payload["snapshot"] and os.path.exists(payload["snapshot"])
    assert [m["id"] for m in moved] == ids


def test_clean_requeue_clears_the_journal(ledger):
    spool.enqueue(session_key=SESSION_KEY, text="x", source=_src(1))
    moved = spool.take_session(SESSION_KEY)
    journal = ledger / "queued_prompts.json.carryover_pending.json"
    assert journal.exists()

    class _NoAdapter:
        def _adapter_for_source(self, source):
            return None

    spool.carry_over_requeue(_NoAdapter(), moved)
    assert not journal.exists(), "requeued slice must clear the journal"
    assert [i["text"] for i in spool.pending()] == ["x"]


def test_crash_between_take_and_requeue_is_replayed_at_startup(ledger):
    """Simulate the 21.12 failure: take_session() ran, gateway died."""
    ids = [spool.enqueue(session_key=SESSION_KEY, text=f"task {n}", source=_src(10 + n)) for n in range(3)]
    spool.take_session(SESSION_KEY, reason="session_reset")
    # Crash: requeue_items / carry_over_requeue never ran.
    assert spool.pending() == []
    assert (ledger / "queued_prompts.json.carryover_pending.json").exists()

    # Next process start: restore_into_runner() must put the work back.
    class _Runner:
        adapter = object()
        restored = []

        def _adapter_for_source(self, source):
            return self.adapter if source.platform == Platform.TELEGRAM else None

        def _enqueue_fifo(self, session_key, event, adapter):
            self.restored.append((session_key, event.text))

    runner = _Runner()
    spool.restore_into_runner(runner)

    # Work is back in the ledger, with original ids and FIFO order intact.
    assert [i["id"] for i in spool.pending()] == ids
    assert [t for _, t in runner.restored] == ["task 0", "task 1", "task 2"]
    # Journal consumed; recovery is audited as evidence.
    assert not (ledger / "queued_prompts.json.carryover_pending.json").exists()
    events = [e["event"] for e in _audit_events(ledger)]
    assert "carryover_recovered" in events


def test_journal_replay_is_idempotent_and_ignores_already_present_ids(ledger):
    spool.enqueue(session_key=SESSION_KEY, text="keep", source=_src(1))
    spool.take_session(SESSION_KEY)
    spool.requeue_items([{"id": "foreign", "session_key": SESSION_KEY, "text": "already here",
                          "source": _src(9), "metadata": {}, "created_at": 1.0}])

    added = spool.recover_pending_carryover()
    assert added == 1  # only the taken item came back; no double-insert
    texts = sorted(i["text"] for i in spool.pending())
    assert texts == ["already here", "keep"]
    assert spool.recover_pending_carryover() == 0  # journal gone -> no-op


def test_no_journal_means_no_replay_noise(ledger):
    spool.enqueue(session_key=SESSION_KEY, text="plain", source=_src(1))
    assert spool.recover_pending_carryover() == 0
    assert [e["event"] for e in _audit_events(ledger)].count("carryover_recovered") == 0
