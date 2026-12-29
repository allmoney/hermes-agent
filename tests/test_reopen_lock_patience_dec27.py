"""DEC27: reopened writer connection must out-wait a sibling write-lock holder.

Live defect (2026-12-27 04:29:51 UTC): `SessionDB was used after close()` was
logged, and 0.5s later the turn died with session_persistence_failed →
"⚠️ No reply: the turn was stopped because session storage was busy".
`_reopen_after_close()` opened its connection with `timeout=1.0` — the only
writer path with no busy retry (normal writes get _WRITE_PATIENCE_S=20s,
transcripts _TRANSCRIPT_WRITE_PATIENCE_S=60s).

These tests pin the fix: the reopen timeout must come from the class patience
constants, not a hard-coded 1.0s literal.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

import hermes_state
from hermes_state import SessionDB

HS = Path(hermes_state.__file__)


def _reopen_source() -> str:
    src = HS.read_text()
    m = re.search(
        r"def _reopen_after_close\(self\).*?(?=\n    @contextmanager|\n    def )",
        src,
        re.S,
    )
    assert m, "_reopen_after_close not found — patch surface moved"
    return m.group(0)


def test_reopen_marker_present() -> None:
    assert "DEC27_PATCH:reopen-lock-patience:v1" in _reopen_source()


def test_reopen_timeout_is_not_the_one_second_literal() -> None:
    """The 1.0s literal was the defect: it left no room for a sibling checkpoint."""
    body = _reopen_source()
    assert "timeout=1.0," not in body, (
        "reopened connection still opens with the 1.0s lock timeout that lost "
        "the transcript at 2026-12-27 04:29:51"
    )
    assert "_WRITE_PATIENCE_S" in body, (
        "reopened connection must inherit the write-path patience constant"
    )


def test_patience_constants_are_still_sane() -> None:
    """Guard the numbers the fix depends on (a silent shrink re-opens the hole)."""
    assert float(SessionDB._WRITE_PATIENCE_S) >= 10.0
    assert float(SessionDB._TRANSCRIPT_WRITE_PATIENCE_S) >= float(
        SessionDB._WRITE_PATIENCE_S
    )


def test_reopen_outwaits_a_real_sibling_lock(tmp_path) -> None:
    """End-to-end: a write on the reopened connection must ride out a sibling lock.

    sqlite3.connect() is lazy — no lock is taken at open time — so the 1.0s
    timeout only bites on the first statement that needs the write lock. That
    is exactly what happened live: the reopen "succeeded", then the transcript
    INSERT hit the checkpoint's write lock and died with "database is locked".
    So the assertion has to be on a real write, not on the open.
    """
    db = tmp_path / "state.db"
    sdb = SessionDB(db)
    sdb.close()

    sdb._reopen_after_close()
    assert sdb._conn is not None, "reopen produced no connection"

    # Sibling holds the write lock for 2s — longer than the old 1.0s timeout.
    blocker = sqlite3.connect(
        str(db), timeout=5.0, isolation_level=None, check_same_thread=False
    )
    blocker.execute("BEGIN IMMEDIATE")

    release = threading.Timer(2.0, blocker.execute, args=("ROLLBACK",))
    release.start()
    acquired = False
    elapsed = 0.0
    try:
        started = time.monotonic()
        # The exact operation that failed live: a write on the reopened handle.
        sdb._conn.execute("BEGIN IMMEDIATE")
        elapsed = time.monotonic() - started
        acquired = True
        sdb._conn.execute("ROLLBACK")
    finally:
        release.join(timeout=15)
        try:
            blocker.close()
        except Exception:
            pass
        try:
            sdb.close()
        except Exception:
            pass

    assert acquired, "write on the reopened connection could not get the lock"
    assert elapsed > 1.2, (
        f"write returned in {elapsed:.2f}s — it did not wait out the 2s holder, "
        "so the 1.0s defect is still present"
    )
