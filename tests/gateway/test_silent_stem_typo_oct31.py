"""Regression: the sentinel fold must catch stem typos but not real prose.

Background (2026-10-26).  A pooled model was told, three times in one job
prompt, to answer with exactly ``[SILENT]``.  It emitted ``[SOLENT]`` instead --
an I->O slip inside the stem -- and the gateway delivered it to the user as
ordinary text.  The live fold only repaired the doubled/short ``S`` prefix
(``token.strip("S") == "ILENT"``), so a substitution or transposition INSIDE the
stem passed through untouched.  Measured before the fix:

    fold('[SOLENT]')  -> '[SOLENT]'   detect -> False
    fold('[SLIENT]')  -> '[SLIENT]'   detect -> False
    fold('[SILNET]')  -> '[SILNET]'   detect -> False
    fold('[SILENCE]') -> '[SILENCE]'  detect -> False
    fold('[SSILENT]') -> '[SILENT]'   detect -> True    (prefix fold worked)

The fix is a one-edit fold anchored on a WHOLE BRACKETED token.  Two sides must
hold: the typos collapse onto the marker, and genuine English prose that merely
contains these letters (``SILENTLY``, ``SILENCE`` as a noun mid-sentence) is
delivered normally.  ``response_filters.py`` sits on the path of every delivery
(cron, webhook, interactive), so an over-broad fold would silently swallow real
alerts -- that is the failure mode these tests guard.
"""

import pytest

from gateway.response_filters import (
    is_autonomous_silence_response,
    is_intentional_silence_response,
)


# Whole-response typos of the sentinel: one edit of SILENT, bracketed as the
# model meant to write it.  Both delivery paths must treat these as silence.
#
# ``[SILEN]`` (nov11): a DROPPED final letter.  It used to sit in REAL_PROSE as
# "truncated stem", which directly contradicted the nov06 deletion rule
# ("[SLENT]" -> silence, live incident 20:22 from freelance-auto-respond) --
# both literals are the same one-deletion class, one letter apart.  Resolved by
# measurement, not preference: the live rule treats a bracketed one-deletion
# stem as the marker (``_within_one_edit_of_silent("SILEN") is True``), so the
# prose entry was asserting behaviour the code never had.  The cost is accepted
# and narrow: only a BRACKETED, whole-response string of exactly this shape is
# swallowed; ordinary prose containing the letters is unaffected.
STEM_TYPOS = [
    "[SOLENT]",    # I -> O substitution (the 2026-10-26 incident)
    "[SLIENT]",    # LI transposition
    "[SILNET]",    # NE transposition
    "[SILENCE]",   # real noun written instead of the marker
    "[SILEN]",     # dropped final letter (same class as [SLENT], nov06)
]


# Forms that already worked before the fix.  The new fold must not disturb the
# path the old one owned.
ALREADY_HANDLED = [
    "[SILENT]",
    "SILENT",
    "[SSILENT]",     # doubled prefix -- owned by the Latin prefix fold
    "[SILENTS]",     # trailing S -- also the prefix fold
    "[СИЛЕНТ]",      # Cyrillic look-alikes
    "[СИЛЕНТНО]",
    "[ЗАТИШЬЕ]",     # genuine Russian synonyms
    "[ТИХО]",
]


# Genuine prose.  Every one of these must be DELIVERED, never swallowed.
REAL_PROSE = [
    "[SILENTLY]",                                   # adverb, quoted
    "Server [SILENTLY] restarted",                  # adverb inside a report
    "The proxy answered SILENTLY and dropped the connection, no error at all.",
    "[ЗАТИШЬЕ] всё штатно",                         # Russian word in a sentence
    "[NOTSILENT]",                                  # different word entirely
]


@pytest.mark.parametrize("marker", STEM_TYPOS)
def test_stem_typo_is_recognised_as_silence(marker):
    """The 2026-10-26 class: a misspelt stem must still suppress delivery."""
    assert is_intentional_silence_response(marker) is True, (
        f"{marker!r} is a one-edit typo of [SILENT] and must fold to the marker"
    )
    assert is_autonomous_silence_response(marker) is True


@pytest.mark.parametrize("marker", ALREADY_HANDLED)
def test_previously_handled_forms_still_work(marker):
    """No regression on the prefixes, script folds and synonyms already owned."""
    assert is_intentional_silence_response(marker) is True
    assert is_autonomous_silence_response(marker) is True


@pytest.mark.parametrize("text", REAL_PROSE)
def test_real_prose_is_still_delivered(text):
    """A fold that swallows these would eat genuine alerts."""
    assert is_intentional_silence_response(text) is False
    assert is_autonomous_silence_response(text) is False


def test_adverb_stays_delivered_even_when_bracketed_alone():
    """The tightest guard: "[SILENTLY]" alone is one edit too far from the stem.

    It is length-8 (not a substitution), carries no sentinel suffix and is a
    real English adverb, so it must not be folded even as a whole token.
    """
    assert is_intentional_silence_response("[SILENTLY]") is False
    assert is_autonomous_silence_response("[SILENTLY]") is False


def test_marker_prefix_on_a_real_report_is_suppressed_only_on_autonomous_lane():
    """``[SILENT] No changes detected`` is the documented autonomous pattern.

    Interactive chat still demands the marker be the ENTIRE response, so a
    report that opens with it is delivered there.  This asymmetry predates the
    stem-typo fix and must survive it.
    """
    text = "[SILENT] No changes detected"
    assert is_autonomous_silence_response(text) is True
    assert is_intentional_silence_response(text) is False
