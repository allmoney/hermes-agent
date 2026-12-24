"""DEC23_CAP_CONTINUATION: a capped turn is a pause, never a delivery.

Measured 2026-12-23 21:17:37: one capped turn closed 11 durably-pending /q
items in 0.24s as ``delivered_anomalous_exit`` — three different tasks closed
by ONE assistant row, and the delivered text was "Не закончил: ход прерван
лимитом вызовов".  The items were unfinished work, so:
  * ``max_iterations_reached(`` must not count as delivery;
  * a capped item stays pending, returns to FIFO head and is re-woken;
  * the continuation loop is bounded so a too-small budget parks instead of
    spinning.
"""
import asyncio
import pytest

from gateway import queued_prompt_spool as spool


def _capped(text="Не закончил: ход прерван лимитом вызовов."):
    return {
        "completed": True,
        "failed": False,
        "partial": False,
        "interrupted": False,
        "final_response": text,
        "turn_exit_reason": "max_iterations_reached(40/40)",
    }


def _answered():
    return {
        "completed": True,
        "failed": False,
        "partial": False,
        "interrupted": False,
        "final_response": "Готово: бэкап снят, расписание поправлено.",
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }


def test_capped_result_is_never_served():
    assert spool.queued_turn_capped(_capped()) is True
    assert spool.queued_turn_served(_capped()) is False


def test_wall_clock_deadline_uses_the_same_reason():
    # DEC23_WALL_CLOCK_DEADLINE reports through max_iterations_reached(...)
    res = _capped()
    res["turn_exit_reason"] = "max_iterations_reached(23/40, wall_clock)"
    assert spool.queued_turn_capped(res) is True
    assert spool.queued_turn_served(res) is False


def test_real_answer_is_still_served():
    assert spool.queued_turn_capped(_answered()) is False
    assert spool.queued_turn_served(_answered()) is True


def test_capped_predicate_is_narrow():
    assert spool.queued_turn_capped({"turn_exit_reason": "text_response(stop)"}) is False
    assert spool.queued_turn_capped({"turn_exit_reason": ""}) is False
    assert spool.queued_turn_capped("not a dict") is False
    assert spool.queued_turn_capped(None) is False


class _Adapter:
    def __init__(self):
        self._pending_messages = {}
        self._session_tasks = {}
        self._active_sessions = {}


class _Runner:
    """Minimal surface used by _requeue_capped_event."""

    def __init__(self):
        self.wakes = []
        self.state = {}

    def _schedule_queued_retry(self, session_key, adapter):
        self.wakes.append(session_key)

    def _session_state(self, session_key):
        class _S:
            class conversation:
                queued_events = []

        return _S()


def test_capped_item_returns_to_fifo_head_and_is_rewoken():
    from gateway.run import GatewayRunner

    runner = _Runner()
    adapter = _Adapter()
    event = type("E", (), {"metadata": {"queue_id": "qid-1"}})()
    ok = asyncio.run(
        GatewayRunner._requeue_capped_event(runner, "sess", adapter, event)
    )
    assert ok is True
    assert adapter._pending_messages["sess"] is event
    assert runner.wakes == ["sess"], "capped item must self-wake, not wait for a word"
    assert event.metadata["queue_cap_continuation_attempt"] == 1


def test_cap_continuation_is_bounded():
    from gateway.run import GatewayRunner

    runner = _Runner()
    adapter = _Adapter()
    event = type("E", (), {"metadata": {"queue_id": "qid-2"}})()
    asyncio.run(GatewayRunner._requeue_capped_event(runner, "sess", adapter, event))
    for _ in range(4):
        asyncio.run(GatewayRunner._requeue_capped_event(runner, "sess", adapter, event))
    assert event.metadata["queue_cap_continuation_attempt"] == 5
    # parked, not spinning: only the first four scheduled a wake
    assert len(runner.wakes) == 4
    assert adapter._pending_messages["sess"] is event
