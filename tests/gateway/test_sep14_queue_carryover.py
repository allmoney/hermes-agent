"""sep14: durable /queue carry-over across conversation boundaries.

Regression coverage for the 2026-09-14 incident: `/new` → `_clear_conversation_scope`
→ `clear_session()` deleted every unacked durable item of the chat (6 tasks lost
at 06:30:24).  A boundary that continues the SAME chat must carry the queue over;
a boundary that intentionally drops work must at least leave a recovery snapshot.

Markers under test: HANDOFF_PATCH_SEP14_QUEUE_CARRYOVER,
HANDOFF_PATCH_SEP14_QUEUE_BOUNDARY_SNAPSHOT.
"""

import ast
import json
import re
from pathlib import Path

import pytest

from gateway import queued_prompt_spool as spool
from gateway.config import Platform
from gateway.session import SessionSource

INSTALL_DIR = Path(__file__).resolve().parents[2]
SESSION_KEY = "agent:main:telegram:dm:210540672"
CARRY_HELPER = "_reattach_carried_over_queue_items"


def _assert_carry_helper_is_bound(src: str) -> None:
    """Every carry-over call site must be the BOUND ``self.`` method.

    sep17: the helper is a method on the gateway runner (defined in
    ``gateway/run.py``), not a module-level function.  A bare name is a runtime
    ``NameError`` that aborts the handler mid-flight — on 2026-09-17 11:42 that
    archived 30 carried items instead of re-attaching them, while this file's
    substring assertion stayed green (it only greps text, never resolution).
    """
    calls = [
        node
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == CARRY_HELPER)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == CARRY_HELPER)
        )
    ]
    assert calls, f"{CARRY_HELPER} call site disappeared from slash_commands.py"
    for call in calls:
        assert isinstance(call.func, ast.Attribute) and getattr(call.func.value, "id", None) == "self", (
            f"slash_commands.py:{call.lineno}: call it as self.{CARRY_HELPER}() — "
            "the bare name is not defined in that module and raises NameError"
        )


class _Adapter:
    pass


class _Runner:
    def __init__(self):
        self.adapter = _Adapter()
        self.restored = []

    def _adapter_for_source(self, source):
        return self.adapter if source.platform == Platform.TELEGRAM else None

    def _enqueue_fifo(self, session_key, event, adapter):
        self.restored.append(
            (session_key, event.text, event.metadata["queue_id"], event)
        )


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    return tmp_path


def _enqueue(session_key=SESSION_KEY, text="task", message_id=None):
    source = {"platform": "telegram", "chat_id": "210540672"}
    if message_id is not None:
        source["message_id"] = str(message_id)
    return spool.enqueue(session_key=session_key, text=text, source=source)


def _audit_events(tmp_path):
    path = tmp_path / "queued_prompts.audit.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_take_session_moves_items_and_keeps_recovery_snapshot(ledger):
    ids = [_enqueue(text=f"task {n}", message_id=100 + n) for n in range(3)]

    moved = spool.take_session(SESSION_KEY, reason="session_reset")

    assert [item["id"] for item in moved] == ids
    assert spool.pending() == []
    snapshots = list((ledger / "queued_prompts.json.cleared").glob("*.json"))
    assert len(snapshots) == 1
    archived = json.loads(snapshots[0].read_text(encoding="utf-8"))
    assert archived["reason"] == "carryover:session_reset"
    assert [item["id"] for item in archived["items"]] == ids
    events = {e["event"] for e in _audit_events(ledger)}
    assert {"archived", "carried_over"} <= events


def test_carry_over_reattaches_in_fifo_order_with_anchor_and_stays_durable(ledger):
    ids = [_enqueue(text=f"task {n}", message_id=200 + n) for n in range(3)]
    moved = spool.take_session(SESSION_KEY, reason="session_reset")
    assert spool.pending() == []

    runner = _Runner()
    assert spool.carry_over_requeue(runner, moved) == 3

    # Durable ledger first: the tasks are queued again under their original ids.
    assert [item["id"] for item in spool.pending()] == ids
    # Live FIFO: same order, same Telegram reply anchor to the original task.
    assert [(text, queue_id) for _, text, queue_id, _ in runner.restored] == [
        ("task 0", ids[0]),
        ("task 1", ids[1]),
        ("task 2", ids[2]),
    ]
    assert [event.message_id for _, _, _, event in runner.restored] == [
        "200",
        "201",
        "202",
    ]
    assert [event.metadata["queue_reply_anchor"] for _, _, _, event in runner.restored] == [
        "200",
        "201",
        "202",
    ]


def test_carry_over_does_not_resurrect_served_items(ledger):
    """oct13 regression: an already-served item must never re-enter the live FIFO.

    ``take_session`` returns the *whole* ledger slice for the key — including
    items previously marked ``served_at`` by ``mark_served``.  Before the fix,
    ``carry_over_requeue`` re-injected every entry and a finished task was
    worked a second time after /new or /reset.
    """
    ids = [_enqueue(text=f"task {n}", message_id=300 + n) for n in range(3)]

    # Real order: the first turn delivered its answer and its item was marked
    # served *in the ledger*; the boundary then reads the ledger and carries
    # everything over.
    spool.mark_served(
        ids[0],
        reason="delivered_anomalous_exit",
        exit_reason="max_iterations_reached()",
    )
    moved = spool.take_session(SESSION_KEY, reason="session_reset")
    assert [item["id"] for item in moved] == ids

    runner = _Runner()
    assert spool.carry_over_requeue(runner, moved) == 2

    # Only the genuinely undone tasks reach the live FIFO, in FIFO order.
    assert [text for _, text, _, _ in runner.restored] == ["task 1", "task 2"]
    live_ids = [qid for _, _, qid, _ in runner.restored]
    assert ids[0] not in live_ids
    # The served entry stays as ledger evidence; it is simply not re-injected.
    by_id = {str(item["id"]): item for item in spool.pending()}
    assert by_id[ids[0]].get("served_at")
    events = [e["event"] for e in _audit_events(ledger)]
    assert "carryover_skipped_served" in events


def test_control_boundary_still_removes_items_but_never_loses_them(ledger):
    """clear_session() must stay lossy-by-design AND recoverable by snapshot."""
    ids = [_enqueue(text=f"task {n}") for n in range(2)]

    spool.clear_session(SESSION_KEY)

    assert spool.pending() == []
    snapshots = list((ledger / "queued_prompts.json.cleared").glob("*.json"))
    assert len(snapshots) == 1
    archived = json.loads(snapshots[0].read_text(encoding="utf-8"))
    assert [item["id"] for item in archived["items"]] == ids
    cleared = [e for e in _audit_events(ledger) if e["event"] == "cleared"]
    assert sorted(e["id"] for e in cleared) == sorted(ids)


def test_requeue_items_is_idempotent(ledger):
    ids = [_enqueue(text="one"), _enqueue(text="two")]
    moved = spool.take_session(SESSION_KEY)

    assert spool.requeue_items(moved) == 2
    assert spool.requeue_items(moved) == 0
    assert [item["id"] for item in spool.pending()] == ids


def test_carry_over_without_live_adapter_keeps_items_durable(ledger):
    _enqueue(text="offline")
    moved = spool.take_session(SESSION_KEY)

    class _NoAdapter:
        def _adapter_for_source(self, source):
            return None

    assert spool.carry_over_requeue(_NoAdapter(), moved) == 0
    assert [item["text"] for item in spool.pending()] == ["offline"]


# --- call-site contract: the boundary handlers must actually carry over ---

def test_reset_handler_requests_carry_over():
    src = (INSTALL_DIR / "gateway" / "slash_commands.py").read_text(encoding="utf-8")
    assert 'HANDOFF_PATCH_SEP14_QUEUE_CARRYOVER' in src
    assert re.search(
        r"_clear_conversation_scope\(\s*session_key,\s*reason=\"session_reset\",\s*"
        r"carry_over=True,?\s*\)",
        src,
    ), "/new must take the durable queue out for carry-over, not delete it"
    assert "self._reattach_carried_over_queue_items(_carried_queue" in src
    assert "gateway.reset.queue_carried" in src
    _assert_carry_helper_is_bound(src)


def test_auto_and_compression_resets_carry_over():
    src = (INSTALL_DIR / "gateway" / "run.py").read_text(encoding="utf-8")
    assert 'reason="auto_reset", carry_over=True' in src
    assert "reason=\"compression_exhausted_reset\"" in src
    assert src.count("carry_over=True") >= 2
    assert "def _reattach_carried_over_queue_items(" in src
    _assert_carry_helper_is_bound(src)


def test_funnel_returns_carried_items_and_archives_at_clear():
    src = (INSTALL_DIR / "gateway" / "run.py").read_text(encoding="utf-8")
    assert "def _clear_conversation_scope(" in src
    assert "carry_over: bool = False" in src
    assert "from gateway.queued_prompt_spool import take_session" in src
    assert "return _carried" in src

    spool_src = (INSTALL_DIR / "gateway" / "queued_prompt_spool.py").read_text(
        encoding="utf-8"
    )
    assert "def take_session(" in spool_src
    assert "def requeue_items(" in spool_src
    assert "def carry_over_requeue(" in spool_src
    assert "_archive_items(session_key, removed, reason=\"clear_session\")" in spool_src


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_carry_over_notice_is_translated(locale):
    text = (INSTALL_DIR / "locales" / f"{locale}.yaml").read_text(encoding="utf-8")
    assert "queue_carried:" in text
    assert "{count}" in text.split("queue_carried:", 1)[1].splitlines()[0]
