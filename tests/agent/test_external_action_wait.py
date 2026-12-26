#!/usr/bin/env python3
"""Tests: explicit external-action wait state (sep22).

Run:  python3 -m pytest tests/agent/test_external_action_wait.py -q
(or:  python3 tests/agent/test_external_action_wait.py)

PAIRED PATCH MARKER: EXTERNAL_WAIT_STATE_SEP22
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.external_action_wait import (  # noqa: E402
    DEFAULT_WAIT_TTL_SECONDS,
    MAX_WAIT_SECONDS,
    ExternalActionWaitStore,
    Origin,
    extract_waiting_tasks,
)
from tools.todo_tool import TodoStore, todo_tool  # noqa: E402

WAITING = [
    {
        "id": "gw-restart",
        "status": "waiting_external",
        "reason": "awaiting manual gateway restart",
        "unblock_condition": "user confirms gateway is back online",
    }
]
EV = {"user": 1, "tool": 2, "delegation": 0, "queue": 0}


def _store(tmp: str, name: str) -> ExternalActionWaitStore:
    return ExternalActionWaitStore(Path(tmp) / f"{name}.sqlite")


def test_waiting_task_requires_explicit_fields():
    items = extract_waiting_tasks(
        [
            {"id": "ok", "status": "waiting_external", "reason": "r",
             "unblock_condition": "u"},
            {"id": "incomplete", "status": "waiting_external"},
            {"id": "pending", "status": "pending"},
        ]
    )
    assert len(items) == 1 and items[0]["id"] == "ok"


def test_registration_fails_without_waiting_task():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "a")
        assert not store.register(
            session_id="s1", generation="g1",
            tasks=[{"id": "t", "status": "completed"}], evidence=EV,
        )
        assert not store.register(
            session_id="s1", generation="g1",
            tasks=[{"id": "t", "status": "pending"}], evidence=EV,
        )


def test_registration_fails_with_independent_pending_work():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "b")
        mixed = WAITING + [{"id": "other", "status": "pending"}]
        assert not store.register(
            session_id="s1", generation="g1", tasks=mixed, evidence=EV,
        )
        # in_progress counts as actionable work too
        mixed2 = WAITING + [{"id": "other", "status": "in_progress"}]
        assert not store.register(
            session_id="s1", generation="g1", tasks=mixed2, evidence=EV,
        )


def test_suppresses_only_identical_internal_retry():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "c")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        # Unchanged internal retry of the same wait → suppress.
        assert store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)
        # Identical live wait must never re-arm (no retry-budget extension).
        assert not store.register(session_id="s1", generation="g1",
                                  tasks=WAITING, evidence=EV, ttl_seconds=60)
        # Still suppressed while unchanged.
        assert store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)


def test_real_user_same_text_never_suppressed():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "d")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        # Even byte-identical user text ("перегрузил" again) continues.
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.REAL_USER)
        # And the failed real-user evaluation consumed the wait: a later
        # identical synthetic retry can no longer hide behind it.
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)


def test_new_evidence_unblocks_synthetic_retry():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "e")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        new_tool = {"user": 1, "tool": 3, "delegation": 0, "queue": 0}
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=new_tool, origin=Origin.INTERNAL_RETRY)
        new_user = {"user": 2, "tool": 2, "delegation": 0, "queue": 0}
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=new_user, origin=Origin.INTERNAL_RETRY)
        new_deleg = {"user": 1, "tool": 2, "delegation": 1, "queue": 0}
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=new_deleg, origin=Origin.INTERNAL_RETRY)
        new_queue = {"user": 1, "tool": 2, "delegation": 0, "queue": 1}
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=new_queue, origin=Origin.INTERNAL_RETRY)


def test_session_isolation():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "f")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        assert not store.evaluate_synthetic_retry(
            session_id="s2", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)
        assert store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)


def test_generation_isolation():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "g")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g2", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)


def test_expiry_fails_open():
    clock = {"t": 1000.0}
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "h")
        store.clock = lambda: clock["t"]
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        clock["t"] = 1059.9
        assert store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)
        clock["t"] = 1060.0
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)
        # Expired row consumed — re-registration allowed, no resurrection.
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)


def test_corruption_fails_open():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "i")
        path = store.path
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        path.write_bytes(b"not a database at all")
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=WAITING,
            evidence=EV, origin=Origin.INTERNAL_RETRY)
        assert not store.register(session_id="s1", generation="g1",
                                  tasks=WAITING, evidence=EV, ttl_seconds=60)


def test_invalid_ttl_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "j")
        assert not store.register(session_id="s1", generation="g1",
                                  tasks=WAITING, evidence=EV, ttl_seconds=0)
        assert not store.register(session_id="s1", generation="g1",
                                  tasks=WAITING, evidence=EV,
                                  ttl_seconds=MAX_WAIT_SECONDS + 1)
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV,
                              ttl_seconds=MAX_WAIT_SECONDS)
        assert DEFAULT_WAIT_TTL_SECONDS <= MAX_WAIT_SECONDS


def test_changed_task_state_fails_open():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp, "k")
        assert store.register(session_id="s1", generation="g1",
                              tasks=WAITING, evidence=EV, ttl_seconds=60)
        changed = [dict(WAITING[0])]
        changed[0] = dict(changed[0], reason="different reason")
        assert not store.evaluate_synthetic_retry(
            session_id="s1", generation="g1", tasks=changed,
            evidence=EV, origin=Origin.INTERNAL_RETRY)


# --- todo_tool waiting_external status --------------------------------------


def test_todo_writes_waiting_external_with_fields():
    store = TodoStore()
    result = json.loads(todo_tool([
        {"id": "gw", "content": "await restart", "status": "waiting_external",
         "reason": "manual gateway restart",
         "unblock_condition": "user confirms restart done"},
    ], store=store))
    assert result["summary"]["waiting_external"] == 1
    item = next(t for t in result["todos"] if t["id"] == "gw")
    assert item["reason"] == "manual gateway restart"
    assert item["unblock_condition"] == "user confirms restart done"


def test_todo_downgrades_incomplete_wait_to_pending():
    store = TodoStore()
    result = json.loads(todo_tool([
        {"id": "gw", "content": "await restart", "status": "waiting_external"},
    ], store=store))
    item = next(t for t in result["todos"] if t["id"] == "gw")
    assert item["status"] == "pending"
    assert "reason" not in item


def test_todo_merge_rejects_wait_without_fields():
    store = TodoStore()
    todo_tool([{"id": "gw", "content": "await", "status": "pending"}],
              store=store)
    result = json.loads(todo_tool(
        [{"id": "gw", "status": "waiting_external"}], merge=True, store=store))
    item = next(t for t in result["todos"] if t["id"] == "gw")
    assert item["status"] == "pending"


def test_todo_receipt_only_on_all_waiting_snapshot():
    store = TodoStore()
    result = json.loads(todo_tool(WAITING, store=store))
    assert "external_wait_receipt" in result
    receipt = result["external_wait_receipt"]
    # An all-pending read does not mint a receipt...
    assert not todo_tool(store=store) or "external_wait_receipt" not in todo_tool(store=store)
    # ...and a write that reopens independent work invalidates the old one.
    todo_tool([
        {"id": "other", "content": "do work", "status": "pending"},
        {"id": "gw", "content": "await restart", "status": "waiting_external",
         "reason": "r", "unblock_condition": "u"},
    ], store=store)
    store2_receipt = receipt  # stale by design: newer snapshot has pending work
    result2 = json.loads(todo_tool(store=store))
    assert "external_wait_receipt" not in result2
    assert store2_receipt != result2.get("external_wait_receipt")


def test_todo_injection_includes_wait_metadata():
    store = TodoStore()
    todo_tool(WAITING, store=store)
    block = store.format_for_injection()
    assert "waiting_external" in block
    assert "Reason:" in block and "unblock:" in block


if __name__ == "__main__":
    import inspect
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and inspect.isfunction(f)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
