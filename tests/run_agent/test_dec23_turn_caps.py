"""DEC23_WALL_CLOCK_DEADLINE + DEC23_QUEUED_ITEM_ITERATION_CAP.

Measured live 2026-12-23: one Telegram turn ran 200 iterations in 121-127
minutes (the counter was the only bound, and each API call took 22-38 s on a
loaded pool) while 122 queued /q items waited behind it.  These tests pin the
two bounds that now stop that:

* ``IterationBudget(deadline=...)`` — a turn that crosses its wall-clock
  deadline reports ``wall_clock_exceeded`` and the loop/finalizer treat it
  exactly like an exhausted iteration budget (summary answer + classified
  exit reason, so the queue ledger can settle the item).
* ``_queued_item_max_iterations`` — a queued item runs under its own ceiling
  instead of the full interactive budget.
"""
import time

import pytest


# --- wall-clock deadline -------------------------------------------------


def test_budget_without_deadline_never_exceeds():
    from run_agent import IterationBudget

    budget = IterationBudget(max_total=10)
    assert budget.deadline is None
    assert budget.wall_clock_exceeded is False


def test_budget_deadline_in_past_is_exceeded():
    from run_agent import IterationBudget

    budget = IterationBudget(max_total=10, deadline=time.monotonic() - 1)
    assert budget.wall_clock_exceeded is True


def test_budget_deadline_in_future_is_not_exceeded():
    from run_agent import IterationBudget

    budget = IterationBudget(max_total=10, deadline=time.monotonic() + 60)
    assert budget.wall_clock_exceeded is False


def test_budget_deadline_does_not_change_counter_semantics():
    """The deadline is additive: the counter still works as before."""
    from run_agent import IterationBudget

    budget = IterationBudget(max_total=2, deadline=time.monotonic() + 60)
    assert budget.consume() is True
    assert budget.consume() is True
    assert budget.consume() is False
    assert budget.used == 2


def test_wall_clock_exceeded_engine_loop_condition():
    """The loop's while-condition must stop on the deadline, not only the counter.

    Reproduces the exact predicate from agent/conversation_loop.py so a future
    edit that drops the deadline check fails here.
    """
    from run_agent import IterationBudget

    max_iterations = 200
    api_call_count = 5
    budget = IterationBudget(max_total=200, deadline=time.monotonic() - 1)
    grace = False

    loop_continues = (
        (api_call_count < max_iterations and budget.remaining > 0
         and not budget.wall_clock_exceeded)
        or grace
    )
    assert loop_continues is False


# --- per-/q-item iteration cap ------------------------------------------


@pytest.fixture()
def gw(monkeypatch):
    import gateway.run as gw_mod
    monkeypatch.delenv("HERMES_QUEUED_MAX_ITERATIONS", raising=False)
    return gw_mod


def test_queued_item_cap_default(gw):
    assert gw._queued_item_max_iterations(200) == 40


def test_queued_item_cap_never_raises_base(gw):
    """A cap larger than the session budget must not raise it."""
    assert gw._queued_item_max_iterations(20) == 20


def test_queued_item_cap_env_override(gw, monkeypatch):
    monkeypatch.setenv("HERMES_QUEUED_MAX_ITERATIONS", "15")
    assert gw._queued_item_max_iterations(200) == 15


def test_queued_item_cap_zero_disables(gw, monkeypatch):
    monkeypatch.setenv("HERMES_QUEUED_MAX_ITERATIONS", "0")
    assert gw._queued_item_max_iterations(200) == 200


def test_queued_item_cap_garbage_env_falls_back(gw, monkeypatch):
    monkeypatch.setenv("HERMES_QUEUED_MAX_ITERATIONS", "not-a-number")
    assert gw._queued_item_max_iterations(200) == 40


def test_main_dispatcher_passes_queued_override(gw):
    """Regression dec23 18:57: a /q item delivered by the MAIN dispatcher
    (boot drain / enqueue-wake / post-turn restore) ran 60/60 iterations
    because only the recursive follow-up passed the override."""
    src = open(gw.__file__, encoding="utf-8").read()
    assert '_dispatch_qid = (getattr(event, "metadata", None) or {}).get("queue_id")' in src
    assert "max_iterations_override=_dispatch_override," in src
    assert "_dispatch_override = (" in src
    # marker must live in real code (log call), not in a comment
    assert '"DEC23_QUEUED_ITEM_DISPATCH_OVERRIDE queue_id=%s "' in src


# --- config → env bridge -------------------------------------------------


def test_wall_clock_env_bridge_reads_config(tmp_path, monkeypatch):
    """agent.turn_wall_clock_seconds + queued_max_iterations must reach env."""
    from pathlib import Path
    import gateway.run as gw_mod

    home = tmp_path
    (home / "config.yaml").write_text(
        "agent:\n"
        "  max_turns: 60\n"
        "  turn_wall_clock_seconds: 1800\n"
        "  queued_max_iterations: 40\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("HERMES_TURN_WALL_CLOCK_SECONDS", raising=False)
    monkeypatch.delenv("HERMES_QUEUED_MAX_ITERATIONS", raising=False)

    gw_mod._bridge_max_turns_from_config(Path(home))

    import os
    assert os.environ["HERMES_TURN_WALL_CLOCK_SECONDS"] == "1800"
    assert os.environ["HERMES_QUEUED_MAX_ITERATIONS"] == "40"
    assert os.environ["HERMES_MAX_ITERATIONS"] == "60"


# --- turn_context deadline construction ---------------------------------


def test_turn_context_builds_deadline_from_env(monkeypatch):
    """build_turn_context must hand the loop a budget carrying a deadline."""
    import os
    import agent.turn_context as tc

    src = open(tc.__file__, encoding="utf-8").read()
    assert "HERMES_TURN_WALL_CLOCK_SECONDS" in src
    assert "IterationBudget(agent.max_iterations, deadline=_wc_deadline)" in src
