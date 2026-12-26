"""Regression net for NOV19_PATCH:session-db-lock-retry:v1.

nov19 incident: a health-watchdog deep scan held the state.db write lock while
the gateway restarted (16:38 UTC). SessionDB construction failed with
"database is locked", the per-path handle cache stored None, and the gateway
ran EVERY later turn unpersisted for its whole lifetime — the user saw
"Session database unavailable" and nothing was written even after the lock
cleared minutes later.

The patch retries lock-class open failures after a cooldown and clears the
startup degradation flag on a successful reopen. Non-lock failures must still
cache None permanently (no retry storm against a corrupt store).

These tests exercise GatewayRunner._open_session_db_for_active_scope on a
lightweight stand-in carrying only the attributes the method touches, so no
full gateway construction (adapters, config, platforms) is needed.
"""

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest


class _RunnerStub:
    """Only the state _open_session_db_for_active_scope reads/writes."""

    def __init__(self):
        self._session_db_handles = {}
        self._session_db_handles_lock = threading.Lock()
        self._session_db_lock_retry_at = {}
        self._SESSION_DB_LOCK_RETRY_S = 30.0
        self._session_db_init_error = None

    # Bind the real method under test.
    from gateway.run import GatewayRunner

    _open_session_db_for_active_scope = (
        GatewayRunner._open_session_db_for_active_scope
    )


@pytest.fixture
def runner(tmp_path, monkeypatch):
    import hermes_state

    monkeypatch.setattr(
        hermes_state, "_default_db_path", lambda: tmp_path / "state.db"
    )
    return _RunnerStub()


def _fail(exc):
    def _ctor(*a, **k):
        raise exc

    return _ctor


def test_transient_lock_failure_is_retried_after_cooldown(runner, tmp_path):
    """The nov19 regression: locked at startup must NOT disable persistence
    for the whole run."""
    import hermes_state

    good = object()
    calls = {"n": 0}

    def _ctor(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise hermes_state.sqlite3.OperationalError("database is locked")
        return good

    with patch.object(hermes_state, "SessionDB", _ctor), patch.object(
        hermes_state, "AsyncSessionDB", lambda db: db
    ):
        first = runner._open_session_db_for_active_scope()
        assert first is None
        assert calls["n"] == 1

        # Inside the cooldown: no retry storm, still None.
        assert runner._open_session_db_for_active_scope() is None
        assert calls["n"] == 1

        # Cooldown elapsed (simulate by rewinding the deadline).
        path = tmp_path / "state.db"
        runner._session_db_lock_retry_at[path] = time.monotonic() - 1
        second = runner._open_session_db_for_active_scope()
        assert second is good
        assert calls["n"] == 2

        # Stable identity afterwards: no further construction.
        assert runner._open_session_db_for_active_scope() is good
        assert calls["n"] == 2


def test_successful_reopen_clears_startup_degradation_flag(runner, tmp_path):
    import hermes_state

    runner._session_db_init_error = "database is locked"
    good = object()
    with patch.object(hermes_state, "SessionDB", lambda *a, **k: good), patch.object(
        hermes_state, "AsyncSessionDB", lambda db: db
    ):
        assert runner._open_session_db_for_active_scope() is good
    assert runner._session_db_init_error is None


def test_non_lock_failure_caches_none_permanently(runner, tmp_path):
    """Corrupt/malformed must not be retried per access."""
    import hermes_state

    calls = {"n": 0}

    def _ctor(*a, **k):
        calls["n"] += 1
        raise hermes_state.sqlite3.DatabaseError(
            "database disk image is malformed"
        )

    with patch.object(hermes_state, "SessionDB", _ctor), patch.object(
        hermes_state, "AsyncSessionDB", lambda db: db
    ):
        assert runner._open_session_db_for_active_scope() is None
        assert runner._open_session_db_for_active_scope() is None
        assert runner._open_session_db_for_active_scope() is None
    assert calls["n"] == 1
    path = tmp_path / "state.db"
    assert path not in runner._session_db_lock_retry_at


def test_busy_class_also_retried(runner, tmp_path):
    import hermes_state

    calls = {"n": 0}

    def _ctor(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise hermes_state.sqlite3.OperationalError("database is busy")
        return object()

    with patch.object(hermes_state, "SessionDB", _ctor), patch.object(
        hermes_state, "AsyncSessionDB", lambda db: db
    ):
        assert runner._open_session_db_for_active_scope() is None
        path = tmp_path / "state.db"
        assert path in runner._session_db_lock_retry_at
        runner._session_db_lock_retry_at[path] = time.monotonic() - 1
        assert runner._open_session_db_for_active_scope() is not None
    assert calls["n"] == 2


def test_raise_on_error_priming_propagates_and_does_not_retry(runner):
    import hermes_state

    with patch.object(
        hermes_state,
        "SessionDB",
        _fail(hermes_state.sqlite3.OperationalError("database is locked")),
    ):
        with pytest.raises(Exception, match="locked"):
            runner._open_session_db_for_active_scope(raise_on_error=True)
    # Priming failure must not leave a retryable cache entry behind.
    assert runner._session_db_handles == {}


def test_stub_without_new_attrs_still_degrades_once(tmp_path, monkeypatch):
    """Old-style stubs (pre-patch attribute set) must not AttributeError."""
    import hermes_state

    class _OldStub:
        def __init__(self):
            self._session_db_handles = {}
            self._session_db_handles_lock = threading.Lock()
            self._session_db_init_error = None

        from gateway.run import GatewayRunner

        _open_session_db_for_active_scope = (
            GatewayRunner._open_session_db_for_active_scope
        )

    monkeypatch.setattr(
        hermes_state, "_default_db_path", lambda: tmp_path / "state.db"
    )
    stub = _OldStub()
    with patch.object(
        hermes_state,
        "SessionDB",
        _fail(hermes_state.sqlite3.OperationalError("database is locked")),
    ), patch.object(hermes_state, "AsyncSessionDB", lambda db: db):
        assert stub._open_session_db_for_active_scope() is None
        # Lazy attr creation happened; second call inside cooldown is None.
        assert stub._open_session_db_for_active_scope() is None
