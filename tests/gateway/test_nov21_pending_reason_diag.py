"""nov21: name the gate that keeps a /q item pending, don't guess it.

``produced no ackable result; keeping pending`` appeared 240 times in the live
gateway log (measured 2026-11-21) and never named the predicate that rejected
the result.  Triage therefore began with a guess between ``completed``,
``interrupted``, ``partial`` and ``turn_exit_reason`` — the four ways the same
message can be produced.

These tests pin the diagnostic itself, not the settle decision: every distinct
rejection shape must map to its OWN label, so a live warning identifies its
cause instead of collapsing into one opaque string.
"""
from __future__ import annotations

import pytest

from gateway import queued_prompt_spool as spool


def _delivered(**overrides):
    """A queued result that actually delivered a real answer."""
    base = {
        "completed": True,
        "failed": False,
        "interrupted": False,
        "partial": False,
        "final_response": "Готовый ответ, доставленный пользователю.",
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }
    base.update(overrides)
    return base


# --- the diagnostic must agree with the real settle predicates -------------


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("text_response(finish_reason=stop)", "succeeded"),
        ("delivered_unclassified_exit", "served"),
        ("partial_stream_recovery", "served"),
        (None, "served"),
    ],
)
def test_settled_shapes_are_labelled_by_their_own_predicate(reason, expected):
    assert spool.queued_turn_pending_reason(_delivered(turn_exit_reason=reason)) == expected


@pytest.mark.parametrize(
    "overrides,expected_prefix",
    [
        ({"failed": True}, "failed="),
        ({"interrupted": True}, "interrupted"),
        ({"final_response": ""}, "empty_final_response"),
        ({"final_response": "   "}, "empty_final_response"),
    ],
)
def test_every_rejection_shape_gets_its_own_label(overrides, expected_prefix):
    """The point of the fix: these used to be one opaque warning."""
    label = spool.queued_turn_pending_reason(_delivered(**overrides))
    assert label.startswith(expected_prefix), label


@pytest.mark.parametrize(
    "overrides,expected_prefix",
    [
        ({"partial": True}, "partial="),
        ({"partial": None}, "partial="),
        ({"completed": False}, "completed="),
        ({"completed": None}, "completed="),
    ],
)
def test_unclassified_exit_gates_are_named(overrides, expected_prefix):
    """``partial``/``completed`` guard ONLY the unclassified branch.

    ``text_response(...)`` is a provider signal of delivery and is trusted
    outright (see queued_turn_served), so these two labels are only reachable
    when the exit reason is unclassified.  Testing them under a text_response
    exit would pin behaviour that does not exist.
    """
    label = spool.queued_turn_pending_reason(
        _delivered(turn_exit_reason="unknown", **overrides)
    )
    assert label.startswith(expected_prefix), label


def test_text_response_exit_is_not_gated_by_partial_or_completed():
    """Pin the documented trust order: a provider text_response wins outright."""
    result = _delivered(partial=True, completed=False)
    assert spool.queued_turn_pending_reason(result) == "served"


def test_unlabelled_exit_names_the_reason_itself():
    """A delivered answer with a reason outside every known class."""
    label = spool.queued_turn_pending_reason(
        _delivered(turn_exit_reason="some_future_exit(kind=x)")
    )
    assert label.startswith("exit_reason=")
    assert "some_future_exit" in label


def test_provider_error_wins_over_every_other_shape():
    """Retry classification is evaluated first, exactly as settle does."""
    result = _delivered(
        final_response="⚠️ Provider error: upstream 429",
        completed=False,
        failed=True,
    )
    assert spool.queued_turn_pending_reason(result) == "provider_error"


def test_non_dict_result_is_named_not_crashed():
    """A None/str result must not raise inside the warning path."""
    for value in (None, "text", 42, []):
        label = spool.queued_turn_pending_reason(value)
        assert label.startswith("not_a_dict("), label


# --- sensitivity: the labels must not be interchangeable -------------------


def test_distinct_shapes_do_not_collapse_to_one_label():
    """Guards against a future edit that returns a constant string."""
    shapes = [
        _delivered(failed=True),
        _delivered(interrupted=True),
        _delivered(final_response=""),
        _delivered(turn_exit_reason="unknown", partial=True),
        _delivered(turn_exit_reason="unknown", completed=False),
        _delivered(turn_exit_reason="future_exit()"),
    ]
    labels = {spool.queued_turn_pending_reason(s) for s in shapes}
    assert len(labels) == len(shapes), labels
