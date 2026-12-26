"""nov22: a transient SQLite lock must not kill a live turn.

Receipt (errors.log, 2026-11-22 04:39/04:43/04:44, session
20261121_232700_76ac210e): one `sqlite3.OperationalError: database is locked`
raised out of hermes_state._execute_write inside the lease-refresh thread called
self.interrupt(hard_cancel=True) and discarded the in-flight turn. The user saw
three turns stop mid-work and asked why the /q queue was abandoned.

The contract has two halves and both are pinned here:

  * sqlite3 lock/busy  -> transient: retry on a bounded, interruptible ladder
  * every other error  -> unchanged: interrupt at once (a lease we cannot
    refresh for an unknown reason must not risk a forked transcript)
"""
import sqlite3
from pathlib import Path

SRC = Path("/usr/local/lib/hermes-agent/run_agent.py").read_text()


def _block() -> str:
    start = SRC.index("def _is_transient_lease_lock(")
    end = SRC.index("durable_turn_lease_thread = threading.Thread", start)
    return SRC[start:end]


def _predicate():
    """Extract the nested predicate and make it callable for behaviour tests."""
    src = _block()
    start = src.index("def _is_transient_lease_lock(")
    end = src.index("def _refresh_durable_turn_lease(")
    ns = {}
    exec("import sqlite3\n" + _dedent(src[start:end]), ns)  # noqa: S102
    return ns["_is_transient_lease_lock"]


def _dedent(s: str) -> str:
    lines = s.splitlines()
    return "\n".join(line[16:] if line.startswith(" " * 16) else line.lstrip()
                     for line in lines)


def test_locked_operational_error_is_transient():
    pred = _predicate()
    exc = sqlite3.OperationalError("database is locked")
    assert pred(exc) is True, (
        "a locked state.db must be treated as transient — treating it as a lost "
        "lease is exactly the nov22 defect that aborted three live turns"
    )


def test_busy_variant_is_transient():
    assert _predicate()(sqlite3.OperationalError("database is busy")) is True


def test_other_operational_error_is_not_transient():
    """'no such table' is a real defect: the strict contract must still fire."""
    pred = _predicate()
    assert pred(sqlite3.OperationalError("no such table: session_turn_leases")) is False


def test_unrelated_exception_is_not_transient():
    pred = _predicate()
    assert pred(OSError("database unavailable")) is False, (
        "an unknown refresh failure must still stop the turn, otherwise a "
        "genuinely lost lease risks a forked transcript"
    )


def test_transient_branch_retries_and_keeps_strict_branch():
    block = _block()
    transient = block.index("if _is_transient_lease_lock(_lease_exc):")
    after = block[transient:]
    retry_part = after[: after.index("logger.warning")]
    assert "continue" in after, "transient branch must continue the loop"
    assert "_lease_refresh_failures += 1" in after, "failures must be counted"
    assert "durable_turn_lease_stop.wait(_backoff)" in after, (
        "retry must sleep on the stop event, not time.sleep, so shutdown is "
        "not delayed by the backoff"
    )
    assert "min(2.0 * _lease_refresh_failures, 30.0)" in after, "backoff cap missing"
    assert "_interrupt_turn(" in after, (
        "the non-transient path must still interrupt the turn"
    )
    assert "could not be refreshed" in after.lower()


def test_counter_resets_on_success():
    block = _block()
    assert block.count("_lease_refresh_failures = 0") >= 2, (
        "counter must be initialised AND reset after a successful refresh, "
        "otherwise the backoff ladder ratchets up permanently"
    )
