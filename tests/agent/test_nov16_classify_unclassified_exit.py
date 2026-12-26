"""nov16: ни один выход из цикла не остаётся с причиной "unknown".

Причина (пункт 2 разбора очереди /q): главный цикл
``run_conversation`` может завершиться ПО УСЛОВИЮ ``while`` (лимит итераций
или бюджет), не выполнив ни одного ``break``, а бюджетные ветки
``finalize_turn`` срабатывают только когда ответа ещё нет
(``final_response is None``) или ждёт кандидат верификации.  Ход, который уже
составил ответ, проваливался с исходным ``"unknown"``.

Это не косметика: ``completed`` в ``finalize_turn`` становится False для
нераспознанной причины, как только ``api_call_count`` достигает лимита —
доставленный ответ выглядел как пустой ход, а ledger /q держал элемент
незакрытым (10 из 105 живых, 171 предупреждение в gateway.log).

Тесты ниже пиннят классификацию и, главное, ПОРЯДОК: вызов обязан стоять
до расчёта ``normal_text_response``, иначе ``completed`` считается по старому
значению и фикс не работает.
"""
from __future__ import annotations

import inspect

import pytest

from agent.turn_finalizer import (
    DELIVERED_UNCLASSIFIED_EXIT,
    classify_unclassified_exit,
    finalize_turn,
    turn_completed,
)


# --- классификация по фактам -------------------------------------------------

@pytest.mark.parametrize("reason", ["unknown", "", None, "  ", "UNKNOWN", "none", "null"])
def test_delivered_text_under_unclassified_exit_gets_its_own_label(reason):
    got = classify_unclassified_exit(reason, "Готовый ответ.", False, False)
    assert got == DELIVERED_UNCLASSIFIED_EXIT
    # Не канонический text_response(: иначе очередь УДАЛИТ запись (ack)
    # вместо хранения доказательства.
    assert not got.startswith("text_response(")
    # completed считается через turn_completed, а не через префикс причины
    assert turn_completed("Готовый ответ.", False, 10, 10, got) is True


@pytest.mark.parametrize("reason", ["unknown", "", None])
def test_empty_answer_is_never_promoted_to_text(reason):
    assert classify_unclassified_exit(reason, None, False, False) == "unclassified_no_response"
    assert classify_unclassified_exit(reason, "", False, False) == "unclassified_no_response"
    assert classify_unclassified_exit(reason, "   \n\t", False, False) == "unclassified_no_response"


def test_failure_keeps_its_own_class_even_with_text():
    """Текст при failed — не доставка: иначе сбой маскируется под ответ."""
    assert classify_unclassified_exit("unknown", "Ответ", True, False) == "unclassified_failure"


def test_interrupt_keeps_its_own_class_even_with_text():
    assert classify_unclassified_exit("unknown", "Ответ", False, True) == "unclassified_interrupt"


def test_failure_wins_over_interrupt():
    """Порядок внутри классификатора: failed проверяется первым."""
    assert classify_unclassified_exit("unknown", "Ответ", True, True) == "unclassified_failure"


@pytest.mark.parametrize(
    "reason",
    [
        "text_response(finish_reason=stop)",
        "max_iterations_reached(10/10)",
        "interrupted_by_user",
        "budget_exhausted",
        "partial_stream_recovery",
        "error_near_max_iterations(boom)",
    ],
)
def test_already_classified_reason_is_returned_untouched(reason):
    assert classify_unclassified_exit(reason, "Ответ", False, False) == reason


# --- completed: то, ради чего классификация нужна ----------------------------

def test_completed_is_true_for_delivered_answer_at_iteration_cap():
    """Лимит итераций + доставленный текст = завершённый ход, не пустой."""
    max_iterations, api_call_count = 10, 10
    final_response, failed = "Ответ пользователю.", False
    reason = classify_unclassified_exit("unknown", final_response, failed, False)
    # Проверяем РЕАЛЬНУЮ функцию решения, не её копию в тесте.
    assert turn_completed(
        final_response, failed, api_call_count, max_iterations, reason
    ) is True


def test_completed_is_false_for_empty_answer_at_iteration_cap():
    max_iterations, api_call_count = 10, 10
    final_response, failed = None, False
    reason = classify_unclassified_exit("unknown", final_response, failed, False)
    assert turn_completed(
        final_response, failed, api_call_count, max_iterations, reason
    ) is False


# --- порядок вызова: фикс бесполезен, если стоит после completed -------------

def test_classification_runs_before_completed_is_computed():
    src = inspect.getsource(finalize_turn)
    call_at = src.index("classify_unclassified_exit(")
    completed_at = src.index("normal_text_response = str(_turn_exit_reason)")
    assert call_at < completed_at, (
        "classify_unclassified_exit должен вызываться ДО расчёта "
        "normal_text_response/completed — иначе completed считается по "
        "'unknown' и доставленный ответ снова выглядит пустым"
    )


# --- связка с очередью /q: ярлык обязан попадать в mark_served --------------

def _result(reason, **over):
    r = {
        "final_response": "Ответ пользователю.",
        "turn_exit_reason": reason,
        "failed": False,
        "interrupted": False,
        "partial": False,
        "completed": True,
    }
    r.update(over)
    return r


def test_queue_marks_served_for_classified_delivery():
    from gateway.queued_prompt_spool import queued_turn_served

    assert queued_turn_served(_result(DELIVERED_UNCLASSIFIED_EXIT)) is True


def test_queue_keeps_item_pending_when_verdict_is_missing():
    from gateway.queued_prompt_spool import queued_turn_served

    assert queued_turn_served(_result(DELIVERED_UNCLASSIFIED_EXIT, completed=False)) is False


def test_queue_keeps_item_pending_for_partial_stream():
    from gateway.queued_prompt_spool import queued_turn_served

    assert queued_turn_served(_result(DELIVERED_UNCLASSIFIED_EXIT, partial=True)) is False


def test_queue_keeps_item_pending_when_failed_or_interrupted():
    from gateway.queued_prompt_spool import queued_turn_served

    assert queued_turn_served(_result(DELIVERED_UNCLASSIFIED_EXIT, failed=True)) is False
    assert queued_turn_served(_result(DELIVERED_UNCLASSIFIED_EXIT, interrupted=True)) is False
