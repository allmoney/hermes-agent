"""Regressions for RU present-tense narration verbs the ack detector missed.

oct24 (Dmitry, tourscan audit): the assistant wrote «Смотрю раздел про
первопричину, там должно быть объяснение.» and the turn ended with no tool
call. Verified against the live detector: has_future_ack=False AND
action_marker=False — «смотрю» is in neither list.

This is the third word-list gap of the same shape:
  MODEB_RU_PROGRESSIVE_ACK_JUL22  → «обновляю / продолжается»
  MODEB_RU_WORKING_ACK_AUG01      → «работаю / фиксирую»
  this file                       → «смотрю / гляжу / ищу / читаю / открываю…»

Each was patched by appending one literal, which guarantees the next gap.
These tests pin the *class*: first-person present-tense narration of an
in-flight action must be treated as an ack, not a final answer.
"""
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import looks_like_codex_intermediate_ack


def _agent(mode=True, api_mode="chat_completions"):
    return SimpleNamespace(
        _intent_ack_continuation=mode,
        api_mode=api_mode,
        model="deepseek-ai/DeepSeek-V4.1-Flash-1017",
        _strip_think_blocks=lambda c: c,
    )


# The exact sentence that ended the tourscan turn.
TOURSCAN_ACK = "Смотрю раздел про первопричину, там должно быть объяснение."

# Same class, other verbs that were never in action_markers.
NARRATION_ACKS = [
    TOURSCAN_ACK,
    "Гляжу, что внутри конфига роутера.",
    "Ищу определение детектора по дереву исходников.",
    "Читаю ключевой блок, там механика отказа.",
    "Открываю файл с регрессом, чтобы сверить форму.",
    "Беру конфиг роутера и сверяю апстримы.",
    "Хожу по логам крона, ищу момент доставки.",
    "Захожу в состояние крона и смотрю violations.",
    "Сверяю canonical с sitemap по всей выборке.",
]


@pytest.mark.parametrize("text", NARRATION_ACKS)
def test_present_tense_narration_is_not_a_final_answer(text):
    """Narration of in-flight work must continue, never end the turn."""
    assert looks_like_codex_intermediate_ack(
        _agent(),
        "продолжай",
        text,
        [{"role": "user", "content": "продолжай"}],
        require_workspace=False,
    ), f"narration swallowed as final answer: {text!r}"


def test_tourscan_ack_after_tools_still_continues():
    """The real incident had prior tool calls — post-tool must stay guarded."""
    msgs = [
        {"role": "user", "content": "Доделай аудит tourscan"},
        {"role": "tool", "content": "sitemap parsed: 12000 urls"},
        {"role": "assistant", "content": "Проверил: 478 лишних URL."},
    ]
    assert looks_like_codex_intermediate_ack(
        _agent(),
        "Доделай аудит tourscan",
        TOURSCAN_ACK,
        msgs,
        require_workspace=False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Готово. Все 478 дублей удалены, sitemap чистый.",
        "Проверка показала: cache-control no-store на всех страницах.",
        "Аудит завершён: 78/100, три дефекта.",
        "Смотрел раздел про первопричину, объяснение нашёл — в маркерах.",
    ],
)
def test_past_tense_reports_stay_final(text):
    """Guard against over-reach: completed reports must not loop."""
    assert not looks_like_codex_intermediate_ack(
        _agent(),
        "что там по аудиту?",
        text,
        [{"role": "user", "content": "что там по аудиту?"}],
        require_workspace=False,
    ), f"completed report wrongly continued: {text!r}"
