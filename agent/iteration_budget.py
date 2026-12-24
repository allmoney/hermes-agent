"""Per-agent iteration budget — thread-safe consume/refund counter.

Extracted from ``run_agent.py``.  Each ``AIAgent`` instance (parent or
subagent) holds an :class:`IterationBudget`; the parent's cap comes from
``max_iterations`` (default 500), each subagent's cap comes from
``delegation.max_iterations`` (default 50).

``run_agent`` re-exports ``IterationBudget`` so existing
``from run_agent import IterationBudget`` imports keep working unchanged.
"""

from __future__ import annotations

import threading


class IterationBudget:
    """Thread-safe iteration counter for an agent.

    Each agent (parent or subagent) gets its own ``IterationBudget``.
    The parent's budget is capped at ``max_iterations`` (default 500).
    Each subagent gets an independent budget capped at
    ``delegation.max_iterations`` (default 50) — this means total
    iterations across parent + subagents can exceed the parent's cap.
    Users control the per-subagent limit via ``delegation.max_iterations``
    in config.yaml.

    ``execute_code`` (programmatic tool calling) iterations are refunded via
    :meth:`refund` so they don't eat into the budget.

    DEC23_WALL_CLOCK_DEADLINE: the iteration counter alone did not bound a
    turn in TIME.  Measured live 2026-12-23: one Telegram session ran
    200 iterations in 121-127 minutes (avg 22-38 s per API call on a loaded
    pool), and every queued /q item behind it waited 1-2 hours.  A turn now
    also carries an absolute ``deadline`` (``time.monotonic()`` basis) that
    the loop checks alongside the counter: reaching it stops the turn the
    same way an exhausted budget does, so the finalizer still produces a
    summary answer and ``max_iterations_reached(...)`` keeps classifying the
    exit for the durable queue ledger.
    """

    def __init__(self, max_total: int, deadline: "float | None" = None):
        self.max_total = max_total
        self._used = 0
        self._lock = threading.Lock()
        # DEC23_WALL_CLOCK_DEADLINE: monotonic absolute deadline (seconds).
        # None = no wall-clock bound (legacy behaviour for subagents/tests).
        self.deadline = deadline

    def consume(self) -> bool:
        """Try to consume one iteration.  Returns True if allowed."""
        with self._lock:
            if self._used >= self.max_total:
                return False
            self._used += 1
            return True

    def refund(self) -> None:
        """Give back one iteration (e.g. for execute_code turns)."""
        with self._lock:
            if self._used > 0:
                self._used -= 1

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_total - self._used)

    @property
    def wall_clock_exceeded(self) -> bool:
        """DEC23_WALL_CLOCK_DEADLINE: True once the turn's deadline passed."""
        if self.deadline is None:
            return False
        import time as _time
        return _time.monotonic() >= self.deadline


__all__ = ["IterationBudget"]
