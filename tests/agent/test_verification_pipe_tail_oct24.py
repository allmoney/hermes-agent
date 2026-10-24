"""Pipe-tail evidence regression (oct24).

The gate kept reporting ``stale`` after every fix because the evidence write
was silently skipped for piped runs: ``pytest -q | tail -2`` reports *tail's*
exit status, so ``_exit_status_is_attributable`` refused the match and
``record_terminal_result`` returned ``None``. The run was real, the verdict was
real, and nothing reached ``verification_events``.

Fix: keep the operator gate strict, but let the runner's own summary line
override it when it unambiguously proves a pass. A failure token anywhere in
the tail must still block the write.
"""

from __future__ import annotations

import pytest

from agent.verification_evidence import (
    _find_canonical_match,
    _output_proves_pass,
    record_terminal_result,
)

ROOT = "/root/.hermes/scripts"
PASS_OUT = "1233 passed in 117.42s"
FAIL_OUT = "3 failed, 7 passed in 0.18s"


@pytest.mark.parametrize(
    "output,expected",
    [
        (PASS_OUT, True),
        ("14 passed in 0.26s", True),
        ("1233 passed, 9 skipped in 12s", True),
        (FAIL_OUT, False),
        ("3 failed in 0.18s", False),
        ("1 error in 2s", False),
        ("", False),
        ("collecting ...", False),
    ],
)
def test_output_proves_pass_reads_the_runner_summary(output, expected):
    assert _output_proves_pass(output) is expected


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/ -q | tail -2",
        "pytest tests/ -q 2>&1 | tail -2",
    ],
)
def test_pipe_with_passing_summary_is_evidence(command):
    """A real passing run behind a pipe must still be recorded."""
    match = _find_canonical_match(command, ["pytest"], 0, PASS_OUT)
    assert match is not None, "piped passing run was not recognised"
    assert match[0] == "pytest"


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/ -q | tail -2",
        "pytest tests/ -q 2>&1 | tail -2",
    ],
)
def test_pipe_with_failing_summary_is_not_evidence(command):
    """Never let a piped failure masquerade as a pass."""
    assert _find_canonical_match(command, ["pytest"], 0, FAIL_OUT) is None


def test_pipe_blocks_when_exit_code_is_nonzero():
    """A non-zero shell status can never prove the test passed."""
    assert _find_canonical_match("pytest tests/ -q | tail -2", ["pytest"], 1, PASS_OUT) is None


def test_unpiped_command_unchanged():
    """The ordinary path keeps attributing status without any output proof."""
    assert _find_canonical_match("pytest tests/ -q", ["pytest"], 0) == ("pytest", ["tests/", "-q"])
    assert _find_canonical_match("pytest tests/ -q", ["pytest"], 0, "") is not None


def test_and_chain_still_gated():
    assert _find_canonical_match("pytest -q && echo ok", ["pytest"], 0) is not None
    assert _find_canonical_match("pytest -q || echo f", ["pytest"], 0) is None


def test_record_terminal_result_writes_for_piped_pass():
    """End-to-end: the ledger row appears, which is what the gate reads."""
    ev = record_terminal_result(
        command="pytest tests/ -q | tail -2",
        cwd=ROOT,
        session_id="test_pipe_tail_oct24",
        exit_code=0,
        output=PASS_OUT,
    )
    assert ev is not None, "piped passing run still skipped evidence recording"
    assert ev["status"] == "passed"
    assert ev["kind"] == "test"
