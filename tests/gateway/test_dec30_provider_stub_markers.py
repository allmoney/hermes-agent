"""DEC30_PROVIDER_STUB_MARKERS: санитизированный ответ об ошибке провайдера —
не ответ на /q задачу.

30.12.2026 живой замер: гейтвей отдаёт пользователю «⚠️ Провайдер не отдал
ответ: No enabled LLM keys pass admission thresholds…» (см.
gateway/run.py:_gateway_provider_error_reply, dec13), а ни
_PROVIDER_ERROR_FINAL_RE, ни _STUB_ANSWER_MARKERS этой формы не знали —
ход с 502 считался успешным ответом, и reconcile_delivered закрывал такие
/q-записи (3 записи: 72dbee7ce7c8, 25121f2a8679, 1d834bdf486a).
"""
import pytest

from gateway import queued_prompt_spool as spool


RU_ERROR = (
    "⚠️ Провайдер не отдал ответ: No enabled LLM keys pass admission "
    "thresholds (5 skipped by CI/GDPval filter)…\nПодробности — в логах шлюза."
)
DEGENERATE = (
    "⚠️ Модель вернула нечитаемый ответ (нечитаемый текст). Ответ не "
    "считается выполнением задачи; подробности — в логах шлюза."
)


@pytest.mark.parametrize(
    "text",
    [
        RU_ERROR,
        "⚠️ Провайдер не отдал ответ. Подробности — в логах шлюза.",
        DEGENERATE,
        "No enabled LLM keys pass admission thresholds (5 skipped by CI/GDPval filter)",
        "All keys exhausted. Last error: HTTP 400: too long",
        "Provider rate limit:\n\nWeekly usage limit reached",
        "The model provider is rate-limiting requests:\n\n429",
        "⚠️ The model provider rejected the request. I kept the raw provider error out of chat",
        "The model server is not responding — it looks like the configured model endpoint is not running",
        "Provider authentication failed. Check the configured credentials",
    ],
)
def test_sanitized_provider_error_is_stub(text):
    assert spool._is_stub_answer(text) is True


def test_real_answer_is_not_stub():
    assert spool._is_stub_answer(
        "## Итог\n\nПроверил живой дамп: 17 views, errors=0. "
        "Провайдер отвечал, ошибка была в конфиге."
    ) is False


def test_report_quoting_stub_is_not_stub():
    """jan01: отчёт, цитирующий заглушку, — ответ, а не заглушка (форма, не слова)."""
    text = (
        "## Что нашёл\n\n"
        "Аудит дал 4 подозрительных: сообщение «⚠️ Провайдер не отдал ответ: "
        "No enabled LLM keys pass admission thresholds» — это санитизированная "
        "ошибка провайдера, а не ответ на задачу."
    )
    assert spool._is_stub_answer(text) is False


@pytest.mark.parametrize(
    "final",
    [
        RU_ERROR,
        "⚠️ Провайдер не отдал ответ. Подробности — в логах шлюза.",
        DEGENERATE,
        "Provider rate limit:\n\nWeekly usage limit reached",
        "⚠️ The model provider rejected the request. I kept the raw provider error out of chat",
    ],
)
def test_sanitized_error_should_retry_not_success(final):
    result = {
        "final_response": final,
        "completed": True,
        "failed": False,
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }
    assert spool.queued_turn_should_retry(result) is True
    assert spool.queued_turn_succeeded(result) is False
    assert spool.queued_turn_served(result) is False


def test_normal_answer_still_succeeds():
    result = {
        "final_response": "## Ответ\n\nЗадача сделана, тесты 12 passed.",
        "completed": True,
        "failed": False,
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }
    assert spool.queued_turn_should_retry(result) is False
    assert spool.queued_turn_succeeded(result) is True
