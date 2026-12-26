"""nov16: a delivered answer under an unclassified exit must not pin /q forever.

The durable queue ledger initialises ``_turn_exit_reason = "unknown"`` and only
overwrites it on the exit paths it knows about.  A queued turn that delivered a
real answer through any other break path therefore reached the gateway with
``turn_exit_reason`` in {"", "unknown", None}; none of the three ack predicates
matched, so the gateway logged "produced no ackable result; keeping pending" and
the item counted as undone work forever.

Measured live before the fix: 10 of 105 spool entries stuck with a delivered
answer (including the request that had just been answered), and 171
"no ackable result" warnings in the gateway log.

These tests pin BOTH directions:
  * an unclassified exit with a genuinely delivered answer is settled
    (``mark_served`` — never ``ack``, the evidence must survive), and
  * every shape that is NOT proof of delivery keeps the item pending, because
    that is the whole reason the durable ledger exists.
"""
from __future__ import annotations

import pytest

from gateway import queued_prompt_spool as spool


def _result(**overrides):
    """A queued-turn result that delivered a real answer under a normal exit."""
    base = {
        "completed": True,
        "failed": False,
        "interrupted": False,
        "partial": False,
        "final_response": "Готовый ответ, доставленный пользователю.",
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }
    base.update(overrides)
    return base


def _disposition(result):
    """The same branch order gateway/run.py uses to settle a queued item."""
    if spool.queued_turn_should_retry(result):
        return "requeue"
    if spool.queued_turn_succeeded(result):
        return "ack"
    if spool.queued_turn_served(result):
        return "mark_served"
    return "pending"


# --- the defect -----------------------------------------------------------


@pytest.mark.parametrize("reason", [None, "", "unknown", "UNKNOWN", " unknown "])
def test_delivered_answer_under_unclassified_exit_is_settled(reason):
    """The regression: these used to stay pending forever."""
    assert _disposition(_result(turn_exit_reason=reason)) == "mark_served"


def test_unclassified_exit_is_marked_served_not_acked():
    """Evidence must survive: mark_served keeps the row, ack deletes it."""
    result = _result(turn_exit_reason="unknown")
    assert spool.queued_turn_served(result) is True
    # succeeded gates ack and must stay False: "unknown" is not a proven exit.
    assert spool.queued_turn_succeeded(result) is False


# --- the fail-safe (must not regress) -------------------------------------


def test_normal_text_response_is_acked():
    assert _disposition(_result()) == "ack"


def test_retryable_provider_error_under_unclassified_exit_is_requeued():
    """A sanitized provider error is not a delivered answer, whatever the exit."""
    result = _result(turn_exit_reason="unknown", final_response="⚠️ provider error: quota exhausted")
    assert _disposition(result) == "requeue"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"final_response": ""}, id="empty-response"),
        pytest.param({"final_response": "   "}, id="whitespace-response"),
        pytest.param({"final_response": None}, id="null-response"),
        pytest.param({"failed": True}, id="failed"),
        pytest.param({"interrupted": True}, id="interrupted"),
        pytest.param({"partial": True}, id="partial-stream"),
        pytest.param({"completed": None}, id="completed-unknown"),
        pytest.param({"completed": False}, id="completed-false"),
        pytest.param({"partial": None}, id="partial-unknown"),
    ],
)
def test_non_delivery_under_unclassified_exit_stays_pending(overrides):
    """Nothing here proves the user saw an answer, so the item must survive."""
    assert _disposition(_result(turn_exit_reason="unknown", **overrides)) == "pending"


@pytest.mark.parametrize(
    "reason",
    ["budget_exhausted", "interrupted_by_user", "all_retries_exhausted_no_response"],
)
def test_unclassified_fix_does_not_widen_known_failure_reasons(reason):
    """Known failure exits stay pending; only the unclassified class moved."""
    assert _disposition(_result(turn_exit_reason=reason)) == "pending"


def test_non_dict_result_is_never_settled():
    for value in (None, "text", [], 42):
        assert spool.queued_turn_served(value) is False
        assert spool.queued_turn_succeeded(value) is False
        assert spool.queued_turn_should_retry(value) is False


# --- the spool effect -----------------------------------------------------


def test_mark_served_stops_counting_but_keeps_the_evidence(tmp_path, monkeypatch):
    """End-to-end on the real ledger: pending count drops, the row survives."""
    ledger = tmp_path / "queued_prompts.json"
    monkeypatch.setattr(spool, "_path", lambda: ledger)

    item_id = spool.enqueue(
        session_key="k1",
        text="unclassified-exit-item",
        source={"platform": "telegram"},
    )
    assert len(spool.pending_unserved()) == 1

    assert spool.mark_served(item_id, reason="delivered_anomalous_exit") is True

    assert spool.pending_unserved() == []          # stops counting as undone work
    assert spool.is_served(item_id) is True
    ids = [item.get("id") for item in spool.pending()]
    assert item_id in ids                          # evidence preserved


def test_mark_served_is_idempotent(tmp_path, monkeypatch):
    ledger = tmp_path / "queued_prompts.json"
    monkeypatch.setattr(spool, "_path", lambda: ledger)
    item_id = spool.enqueue(session_key="k1", text="item-1", source={"platform": "telegram"})
    assert spool.mark_served(item_id) is True
    assert spool.mark_served(item_id) is False
