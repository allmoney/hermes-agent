"""Regression: SQLite >= 3.5x 'returned NULL without setting an exception'.

Upstream hermes-agent #85079 / PR #85065.

The contended-WAL-append retry predicate used to be message-scoped to the
single string "no more rows available" (#74934). On SQLite 3.53.1 (the
build Hermes bundles) the SAME transient failure surfaces as

    <TrackedConnection ...> returned NULL without setting an exception

which escaped the retry net and hard-failed legitimate turns as
``session_persistence_failed:unknown``. ``hermes doctor`` reports such a
database as healthy, so the operator is pointed at disk/corruption that
is not the problem.

This test fails on the pre-fix predicate and passes after it.
"""
import sqlite3

import pytest

from hermes_state import SessionDB


NULL_NO_EXC = "returned NULL without setting an exception"
NO_MORE_ROWS = "no more rows available"


class _Exc(Exception):
    """Stand-in carrying the engine message (class varies by SQLite build)."""


def _predicate_from_source():
    """Extract the real predicate the write path uses, without a live DB.

    Re-implementing the predicate here would let the test pass while the
    production code stays broken, so pull the marker tuple straight out of
    the module source and assert against that.
    """
    import inspect
    import re

    src = inspect.getsource(SessionDB._execute_write)
    match = re.search(
        r"_TRANSIENT_APPEND_MARKERS\s*=\s*\((.*?)\)",
        src,
        re.S,
    )
    assert match, "retry marker tuple not found in _execute_write"
    return tuple(
        s.lower() for s in re.findall(r'"([^"]+)"', match.group(1))
    )


def test_predicate_covers_both_sqlite_spellings():
    markers = _predicate_from_source()
    assert NO_MORE_ROWS.lower() in markers, (
        "legacy spelling dropped — #74934 regressed"
    )
    assert NULL_NO_EXC.lower() in markers, (
        "SQLite >= 3.5x spelling missing — contended WAL appends will "
        "hard-fail turns as session_persistence_failed:unknown (#85079)"
    )


@pytest.mark.parametrize(
    "message",
    [
        NO_MORE_ROWS,
        NULL_NO_EXC,
        f"<TrackedConnection object at 0x7f00> {NULL_NO_EXC}",
        f"SomePrefix: {NULL_NO_EXC}",
    ],
)
def test_both_spellings_are_classified_transient(message):
    """Both spellings must match the marker predicate (case-insensitive)."""
    markers = _predicate_from_source()
    lowered = message.lower()
    assert any(m in lowered for m in markers), (
        f"transient append error not retried: {message!r}"
    )


def test_unrelated_errors_still_propagate():
    """The widening must not swallow genuine corruption/disk errors."""
    markers = _predicate_from_source()
    for message in (
        "database disk image is malformed",
        "unable to open database file",
        "database or disk is full",
        "file is not a database",
    ):
        assert not any(m in message.lower() for m in markers), (
            f"{message!r} must NOT be classified as a transient append retry"
        )


def test_real_sqlite_error_matches():
    """A real sqlite3 error whose text carries the marker is recognised."""
    markers = _predicate_from_source()
    exc = sqlite3.InterfaceError(f"<conn> {NULL_NO_EXC}")
    assert any(m in str(exc).lower() for m in markers)
