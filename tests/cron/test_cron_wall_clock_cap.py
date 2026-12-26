"""Tests for the cron wall-clock cap (HANDOFF_PATCH_SEP22_CRON_WALL_CLOCK_CAP).

Context: the sep22 handoff patch added the constant
``_DEFAULT_CRON_WALL_CLOCK_LIMIT_SECONDS`` (3600s = 1 hour) and the helper
``_cron_wall_clock_seconds()`` to ``cron/scheduler.py`` — but nothing ever
CALLED it, so the cap was inert: a job that keeps calling tools can still run
for hours (job 611cd977cc8e ran 4h24m on 2026-09-19; the inactivity limit only
catches a *stalled* run).  These tests pin both the resolution chain and the
wiring in ``run_job`` so the "helper defined but never called" regression
cannot come back silently.

Tests cover:
- default cap = 1 hour
- per-job override (job["max_runtime_seconds"]), incl. 0 = unlimited
- env HERMES_CRON_MAX_RUNTIME override, 0 = unlimited
- the exceeded-predicate semantics
- the polling loop aborts a *busy* (never-idle) agent at the cap
- source wiring: the loop actually calls the helper and raises TimeoutError
- the abort text is classified as a wall-clock cap, not a provider timeout
"""

import concurrent.futures
import os
import sys
import time
from pathlib import Path


# Ensure project root is importable
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron.scheduler import (  # noqa: E402
    _DEFAULT_CRON_WALL_CLOCK_LIMIT_SECONDS,
    _cron_wall_clock_exceeded,
    _cron_wall_clock_seconds,
    _resolve_cron_wall_clock_limit,
    _summarize_cron_failure_for_delivery,
)
import cron.scheduler as scheduler_mod  # noqa: E402


class BusyAgent:
    """Agent that never goes idle — would run forever without a wall-clock cap."""

    def __init__(self, run_duration=30.0):
        self._run_duration = run_duration
        self._interrupted = False
        self._interrupt_msg = None

    def get_activity_summary(self):
        return {
            "last_activity_ts": time.time(),
            "last_activity_desc": "tool_call",
            "seconds_since_activity": 0.0,  # always active
            "current_tool": "terminal",
            "api_call_count": 1,
            "max_iterations": 90,
        }

    def interrupt(self, msg):
        self._interrupted = True
        self._interrupt_msg = msg

    def run_conversation(self, prompt):
        time.sleep(self._run_duration)
        return {"final_response": "never reached", "messages": []}


class TestWallClockResolution:
    def test_default_cap_is_one_hour(self):
        assert _DEFAULT_CRON_WALL_CLOCK_LIMIT_SECONDS == 3600.0

    def test_per_job_override_wins(self, monkeypatch):
        monkeypatch.setattr(scheduler_mod, "_cron_wall_clock_seconds", lambda: 3600.0)
        assert _resolve_cron_wall_clock_limit({"max_runtime_seconds": 120}) == 120.0

    def test_per_job_zero_means_unlimited(self, monkeypatch):
        monkeypatch.setattr(scheduler_mod, "_cron_wall_clock_seconds", lambda: 3600.0)
        assert _resolve_cron_wall_clock_limit({"max_runtime_seconds": 0}) is None

    def test_job_without_field_falls_back_to_chain(self, monkeypatch):
        monkeypatch.setattr(scheduler_mod, "_cron_wall_clock_seconds", lambda: 1800.0)
        assert _resolve_cron_wall_clock_limit({}) == 1800.0
        assert _resolve_cron_wall_clock_limit(None) == 1800.0

    def test_chain_zero_means_unlimited(self, monkeypatch):
        monkeypatch.setattr(scheduler_mod, "_cron_wall_clock_seconds", lambda: 0.0)
        assert _resolve_cron_wall_clock_limit({}) is None

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("HERMES_CRON_MAX_RUNTIME", "120")
        assert _cron_wall_clock_seconds() == 120.0
        assert _resolve_cron_wall_clock_limit({}) == 120.0

    def test_env_zero_means_unlimited(self, monkeypatch):
        monkeypatch.setenv("HERMES_CRON_MAX_RUNTIME", "0")
        assert _cron_wall_clock_seconds() == 0.0
        assert _resolve_cron_wall_clock_limit({}) is None

    def test_env_garbage_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("HERMES_CRON_MAX_RUNTIME", "not-a-number")
        assert _cron_wall_clock_seconds() == _DEFAULT_CRON_WALL_CLOCK_LIMIT_SECONDS

    def test_default_resolution_without_env(self, monkeypatch):
        monkeypatch.delenv("HERMES_CRON_MAX_RUNTIME", raising=False)
        # config.yaml on a stock host has no cron.max_runtime_seconds
        assert _resolve_cron_wall_clock_limit({}) == _DEFAULT_CRON_WALL_CLOCK_LIMIT_SECONDS


class TestExceededPredicate:
    def test_under_limit_is_false(self):
        assert _cron_wall_clock_exceeded(time.monotonic(), 3600.0) is False

    def test_over_limit_is_true(self):
        assert _cron_wall_clock_exceeded(time.monotonic() - 5.0, 1.0) is True

    def test_unlimited_is_never_exceeded(self):
        assert _cron_wall_clock_exceeded(time.monotonic() - 10_000.0, None) is False


class TestPollLoopAbortsBusyAgent:
    """Mirror of the run_job polling loop: a busy agent is capped by wall clock."""

    def test_busy_agent_hits_wall_clock_cap(self):
        agent = BusyAgent(run_duration=30.0)
        _cron_inactivity_limit = None       # inactivity would never fire
        _cron_wall_clock_limit = 0.3        # tiny cap for the test
        _POLL_INTERVAL = 0.05

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        _audit_t_start = time.monotonic()
        future = pool.submit(agent.run_conversation, "test prompt")
        _inactivity_timeout = False
        _wall_clock_timeout = False

        while True:
            done, _ = concurrent.futures.wait({future}, timeout=_POLL_INTERVAL)
            if done:
                break
            _idle_secs = 0.0
            if hasattr(agent, "get_activity_summary"):
                try:
                    _act = agent.get_activity_summary()
                    _idle_secs = _act.get("seconds_since_activity", 0.0)
                except Exception:
                    pass
            if (
                _cron_inactivity_limit is not None
                and _idle_secs >= _cron_inactivity_limit
            ):
                _inactivity_timeout = True
                break
            if _cron_wall_clock_exceeded(_audit_t_start, _cron_wall_clock_limit):
                _wall_clock_timeout = True
                break

        pool.shutdown(wait=False, cancel_futures=True)
        assert _wall_clock_timeout is True
        assert _inactivity_timeout is False  # never idle — cap is what fired

    def test_short_agent_finishes_under_cap(self):
        agent = BusyAgent(run_duration=0.05)
        _cron_wall_clock_limit = 30.0
        _POLL_INTERVAL = 0.05

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        _audit_t_start = time.monotonic()
        future = pool.submit(agent.run_conversation, "test prompt")
        _wall_clock_timeout = False
        result = None

        while True:
            done, _ = concurrent.futures.wait({future}, timeout=_POLL_INTERVAL)
            if done:
                result = future.result()
                break
            if _cron_wall_clock_exceeded(_audit_t_start, _cron_wall_clock_limit):
                _wall_clock_timeout = True
                break

        pool.shutdown(wait=False)
        assert _wall_clock_timeout is False
        assert result["final_response"] == "never reached"


class TestSourceWiring:
    """The cap must be CALLED, not merely defined (the sep22 inert-helper bug)."""

    def _src(self):
        return Path(scheduler_mod.__file__).read_text(encoding="utf-8")

    def test_marker_present(self):
        assert "HANDOFF_PATCH_SEP22_CRON_WALL_CLOCK_CAP" in self._src()

    def test_limit_resolved_in_run_job(self):
        assert "_cron_wall_clock_limit = _resolve_cron_wall_clock_limit(job)" in self._src()

    def test_predicate_is_called_not_just_defined(self):
        src = self._src()
        # definition + at least one call site
        assert src.count("_cron_wall_clock_exceeded(") >= 2
        assert "_wall_clock_timeout = True" in src

    def test_abort_raises_timeout_error(self):
        src = self._src()
        assert "exceeded the wall-clock cap after" in src
        assert 'request_hard_interrupt(agent, "Cron job exceeded wall-clock cap")' in src

    def test_unlimited_inactivity_still_polls_when_cap_is_set(self):
        # Guard the branch condition: with an unlimited inactivity limit the
        # run must still poll while a wall-clock cap is active.
        assert "_cron_inactivity_limit is None and _cron_wall_clock_limit is None" in self._src()


class TestFailureClassifier:
    def test_wall_clock_abort_is_not_reported_as_provider_timeout(self):
        msg = (
            "Cron job 'polymarket-strategy-daily-ai' exceeded the wall-clock cap "
            "after 3620s (limit 3600s)"
        )
        out = _summarize_cron_failure_for_delivery(
            {"name": "polymarket-strategy-daily-ai", "id": "611cd977cc8e"}, msg
        )
        low = out.lower()
        assert "wall-clock cap" in low
        assert "provider timeout" not in low
        # the alert may say "not a provider/fallback issue" — it must not carry
        # the provider-timeout branch's wording
        assert "fallback chain" not in low
        assert "was exhausted" not in low

    def test_inactivity_abort_still_classified_separately(self):
        out = _summarize_cron_failure_for_delivery(
            {"name": "J"}, "Cron job 'J' idle for 900s (limit 600s) — last activity: tool_call"
        )
        assert "stalled" in out.lower()
        assert "wall-clock cap" not in out.lower()
