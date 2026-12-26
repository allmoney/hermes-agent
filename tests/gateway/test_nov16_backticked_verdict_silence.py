"""Backticked verdict tokens must not resurrect an empty-tick note.

Job f3e65383a735 (freelance-auto-respond) delivered this to the operator on
2026-11-14 23:49 -- a tick that did no work reported itself as a result:

    [OUTPUT]
    Вывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.

    [**SILENT**]

Two independent reasons made the silence filter miss it:

1. ``_NEGATABLE`` matched only the bare ``[SENT]`` spelling.  The model had
   backticked it (`` `[SENT]` ``), so the postfix-negation strip did not
   consume the series and a live ``[SENT]`` survived.
2. The trailing ``[**SILENT**]`` was markdown-bolded, so the bare-token tail
   anchor never matched either.

Either one alone flips ``_is_empty_output_note`` to False, which reclassifies
the note as a report and delivers it.  Both spellings are ordinary model
output when it quotes tool text, so both must be tolerated.

The negative controls below are the other half of the contract: a tick that
DID send replies, or one that genuinely failed, must still reach the user.
"""

import pytest

from gateway.response_filters import (
    _is_empty_output_note,
    is_autonomous_silence_response,
)

# Verbatim from the delivered message (job f3e65383a735, 2026-11-14 23:49).
DELIVERED_NOV14 = (
    "[OUTPUT]\n"
    "Вывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.\n"
    "\n"
    "[**SILENT**]"
)

SILENT_CASES = {
    "delivered_nov14_verbatim": DELIVERED_NOV14,
    "backticked_series_bold_marker": (
        "Вывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.\n\n[**SILENT**]"
    ),
    "backticked_series_plain_marker": (
        "[OUTPUT]\nВывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.\n\n[SILENT]"
    ),
    "backticked_series_only": "Вывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.",
    "bare_series_nov15_shape": "Вывод пустой, exit_code 0, строк [SENT] и [ERR] нет.",
    "bare_marker": "[SILENT]",
    "bold_marker": "[**SILENT**]",
    "underscore_marker": "[__SILENT__]",
}

DELIVER_CASES = {
    "report_with_leading_verdict": "[SENT] Отправил 2 отклика на заявки про парсинг.",
    "report_with_backticked_verdict": "Отправил `[SENT]` на заявку «нужен парсер».",
    "technical_error": "[ERR] Скрипт упал rc=1 при авторизации.",
    "report_counting_both": "Отчёт: [SENT] 3, [ERR] 0. Обработано 12 заявок за тик.",
    "marker_quoted_midsentence": "Я рассматривал [SILENT], но вот отчёт: отправлено 2.",
    "positive_after_negated_other": (
        "Ошибок нет, но [SENT] один отклик ушёл клиенту по заявке про вёрстку."
    ),
}


@pytest.mark.parametrize("name,text", sorted(SILENT_CASES.items()))
def test_backticked_and_bolded_forms_are_silence(name, text):
    assert is_autonomous_silence_response(text) is True, name


@pytest.mark.parametrize("name,text", sorted(DELIVER_CASES.items()))
def test_real_reports_and_errors_still_deliver(name, text):
    assert is_autonomous_silence_response(text) is False, name


#: Shapes that carry actual prose about emptiness.  ``_is_empty_output_note``
#: is the PROSE lane and by contract only decides these -- a bare marker is
#: settled earlier by the marker rules, so it must NOT be asserted here.
PROSE_NOTE_CASES = {
    k: v for k, v in SILENT_CASES.items() if "пустой" in v
}


@pytest.mark.parametrize("name,text", sorted(PROSE_NOTE_CASES.items()))
def test_empty_output_note_recognised(name, text):
    """The prose-note lane must agree with the marker lane on these shapes."""
    assert _is_empty_output_note(text) is True, name


def test_nov14_delivered_text_explicitly():
    """Pin the exact delivered wording so the regression cannot return."""
    assert is_autonomous_silence_response(DELIVERED_NOV14) is True
    assert _is_empty_output_note(DELIVERED_NOV14) is True
