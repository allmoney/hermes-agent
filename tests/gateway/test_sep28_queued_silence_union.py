"""sep28: the queued/replay lane must suppress replayed CRON sentinels.

``gateway/run.py`` re-sends a stored payload on the queued-follow-up branch.
Its guard originally consulted only the strict interactive predicate, which
misses the cron shapes (marker as its own first/last line, or a ``[SILENT] …``
prefix), so a stale sentinel could still reach Telegram.  The branch now ORs the
autonomous matcher in — but never for a failed turn, because a failed run must
stay loud.

Marker: HANDOFF_PATCH_SEP28_QUEUED_AUTONOMOUS_SILENCE
"""

import pytest

from gateway.response_filters import (
    is_autonomous_silence_response,
    is_intentional_silence_agent_result,
)


def queued_guard(response, result=None):
    """Mirror of the queued-branch predicate in ``gateway/run.py``."""
    result = {"failed": False} if result is None else result
    return is_intentional_silence_agent_result(result, response) or (
        not result.get("failed") and is_autonomous_silence_response(response)
    )


CRON_SHAPES = [
    "[SILENT]",
    "[SILENT] no changes",
    "Snapshot is clean\n[SILENT]",
    "[\u9759\u9ed8]",
    "\u0421\u041d\u0410\u041f\u0428\u041e\u0422 \u0427\u0418\u0421\u0422\n[\u0421\u0418\u041b\u0415\u041d\u0422]",
]

REAL_CONTENT = [
    "Snapshot is clean",
    "git-drift: 3 repos dirty, 2 pushed",
    "I considered staying [SILENT] but here is the summary",
    "",
    "   ",
]


@pytest.mark.parametrize("payload", CRON_SHAPES)
def test_cron_shapes_suppressed_on_queued_lane(payload):
    assert queued_guard(payload) is True


@pytest.mark.parametrize("payload", ["[SILENT] no changes", "Snapshot is clean\n[SILENT]"])
def test_union_closes_the_strict_predicate_gap(payload):
    assert is_intentional_silence_agent_result({"failed": False}, payload) is False
    assert is_autonomous_silence_response(payload) is True


@pytest.mark.parametrize("payload", REAL_CONTENT)
def test_real_content_still_delivered(payload):
    assert queued_guard(payload) is False


def test_failed_turn_is_never_silenced():
    assert queued_guard("[SILENT] no changes", {"failed": True}) is False


def test_truncated_sentinel_is_not_suppressed_on_this_lane():
    # Documented limitation: '[SI' is a fragment.  ``is_partial_silence_marker``
    # is deliberately NOT used here — 'No' is a prefix of 'NO_REPLY'.
    assert queued_guard("[SI") is False


def test_queued_branch_in_run_py_is_wired_to_the_union():
    """The mirrored predicate must stay wired into the real queued-send branch."""
    import pathlib

    src = (
        pathlib.Path(__file__).resolve().parents[2] / "gateway" / "run.py"
    ).read_text(encoding="utf-8")
    marker = "HANDOFF_PATCH_SEP28_QUEUED_AUTONOMOUS_SILENCE"
    assert marker in src, "queued-lane guard marker missing from run.py"
    branch = src.split(marker, 1)[1][:900]
    assert "is_autonomous_silence_response(" in branch
    assert '_delivery_result.get("failed")' in branch
    assert "_intentional_silence" in branch
