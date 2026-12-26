"""Diagnostic trace for empty gateway turns (nov05, task: log `result` in else).

The user-visible placeholder ("no response was generated") hides WHY a turn
came back empty. DIAG_PATCH_NOV05_RESULT_TRACE logs the shape so the next
occurrence is diagnosable from the log. These tests pin the log contract and
prove the patch changes NO delivery behaviour.
"""
import logging
import sys

sys.path.insert(0, "/usr/local/lib/hermes-agent")

import pytest

from gateway.run import _normalize_empty_agent_response as norm

PLACEHOLDER = "no response was generated"
MARK = "DIAG_NOV05 empty-turn"


@pytest.fixture
def caplog_records(caplog):
    caplog.set_level(logging.DEBUG, logger="gateway.run")
    return caplog


def _diag(caplog):
    return [r.getMessage() for r in caplog.records if MARK in r.getMessage()]


def test_empty_response_is_logged(caplog_records):
    norm({"api_calls": 3, "final_response": ""}, "")
    logs = _diag(caplog_records)
    assert len(logs) == 1, logs
    assert "len(final_response)=0" in logs[0]


def test_whitespace_response_is_logged(caplog_records):
    norm({"api_calls": 3, "final_response": "   \n  "}, "")
    logs = _diag(caplog_records)
    assert len(logs) == 1
    assert "len(final_response)=6" in logs[0]


def test_silent_marker_is_visible_in_log(caplog_records):
    """A bare [SILENT] arriving here is a bug worth seeing, not a quiet turn."""
    norm({"api_calls": 3, "final_response": "[SILENT]"}, "")
    logs = _diag(caplog_records)
    assert len(logs) == 1
    assert "[SILENT]" in logs[0]


def test_final_response_head_is_logged_when_response_arg_empty(caplog_records):
    norm({"api_calls": 3, "final_response": "частичный"}, "")
    logs = _diag(caplog_records)
    assert len(logs) == 1
    assert "head='частичный'" in logs[0]


def test_real_response_short_circuits_without_log(caplog_records):
    got = norm({"api_calls": 3, "final_response": "ответ"}, "ответ")
    assert got == "ответ"
    assert _diag(caplog_records) == [], "must not log when a real answer is delivered"


def test_interrupted_turn_is_not_logged(caplog_records):
    norm({"interrupted": True, "api_calls": 5, "final_response": ""}, "")
    assert _diag(caplog_records) == []


def test_zero_api_calls_is_not_logged(caplog_records):
    norm({"api_calls": 0, "final_response": ""}, "")
    assert _diag(caplog_records) == []


def test_hidden_reasoning_turn_is_not_logged(caplog_records):
    err = "Codex response remained incomplete after 3 attempts"
    norm({"api_calls": 3, "partial": True, "error": err, "final_response": err}, "")
    assert _diag(caplog_records) == []


def test_delivery_text_unchanged_by_patch(caplog_records):
    """The patch is diagnostic only: the placeholder text is byte-identical."""
    got = norm({"api_calls": 3, "final_response": ""}, "")
    assert PLACEHOLDER in got
    assert got == (
        "⚠️ Processing completed but no response was generated. "
        "This may be a transient error — try sending your message again."
    )


def test_logging_failure_never_breaks_the_turn(monkeypatch, caplog_records):
    """A broken logger must not turn a cosmetic log into a lost message."""
    class Boom(dict):
        def get(self, k, d=None):
            if k == "final_response":
                raise RuntimeError("boom")
            return super().get(k, d)

    got = norm(Boom({"api_calls": 3}), "")
    assert PLACEHOLDER in got, "exception in the diag block escaped into delivery"
