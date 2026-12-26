"""nov04: silence-marker fold must survive the spelling models actually use.

Incident: cron `freelance-auto-respond` (f3e65383a735) suppressed correctly
after the prompt fix, but two ticks still reached the operator as alerts:

    13-08-41 :: e  [~SILENT]     <- stray tilde
    13-14-43 :: e  [沉默]        <- Chinese "silent", not the known 静默

Both are the same marker intent. The fold in `LIVE_GATEWAY_SILENT_MARKERS`
knew 静默 only, so `[沉默]` canonicalised to `[沉]` and never matched
`[SILENT]`; `[~SILENT]` kept the tilde inside the brackets. Neither is a
prompt problem — the model was trying to stay quiet.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.response_filters import (  # noqa: E402
    is_autonomous_silence_response,
    is_intentional_silence_response,
)


# ── the two shapes seen in production ─────────────────────────────────────
@pytest.mark.parametrize("raw", [
    "[~SILENT]",
    "[SILENT~]",
    "[~SILENT~]",
    " [~SILENT] ",
    "[沉默]",
    "[静默]",
    "[ 沉默 ]",
])
def test_incident_markers_are_suppressed(raw):
    assert is_autonomous_silence_response(raw), (
        f"{raw!r} was delivered as an alert even though it is a silence marker"
    )


# ── the fix must not turn real reports into silence ───────────────────────
@pytest.mark.parametrize("raw", [
    "Ключ отключён: poisoned 429_rate_limited",
    "тишина в эфире",
    "No silent failures today: 4 alerts sent",
    "Откликов нет, но найдено 3 заказа — проверь руками",
])
def test_real_content_is_still_delivered(raw):
    assert not is_autonomous_silence_response(raw), (
        f"{raw!r} is substantive output and must reach the operator"
    )


# ── interactive lane keeps its stricter contract ──────────────────────────
def test_interactive_lane_accepts_clean_marker():
    assert is_intentional_silence_response("[SILENT]")


def test_interactive_lane_rejects_prose():
    """The interactive rule is an EXACT match — real prose is never silence."""
    assert not is_intentional_silence_response(
        "Отчёт: 3 заказа, отклики отправлены"
    )
    assert not is_intentional_silence_response("[SILENT] 3 заказа")


def test_cjk_fold_covers_both_spellings():
    """沉默 and 静默 must both fold onto the same sentinel."""
    from gateway import response_filters as rf

    a = rf._fold_silence_marker_script("[沉默]")
    b = rf._fold_silence_marker_script("[静默]")
    assert a == b == "[SILENT]", f"fold mismatch: {a!r} vs {b!r}"
