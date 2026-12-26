"""nov16: транслит маркера тишины — тоже тишина, но прозу не глотаем.

Факт: аудит выходов крона нашёл доставленный ответ `[PROPUSK]` (прогон 17:43).
В наборе маркеров были только кириллические написания, поэтому латинская
транслитерация проходила все проверки и уходила оператору как отчёт.

Границы: маркер обязан занимать строку целиком и укладываться в лимит, поэтому
настоящий отчёт, начинающийся с такого слова, по-прежнему доставляется.
"""

from __future__ import annotations

import pytest

from gateway.response_filters import is_autonomous_silence_response


@pytest.mark.parametrize(
    "text",
    ["[PROPUSK]", "[propusk]", "[Propusk]", "[TIKHO]", "[GLUKHO]",
     "[PAUZA]", "[MOLCHU]", "[SKIP]", "[PUSTO]"],
)
def test_latin_transliterated_silence_is_silence(text):
    assert is_autonomous_silence_response(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "[PROPUSK] продолжаю проверку заявок",
        "[SENT] Отправил 2 отклика на заявки",
        "Отчёт: [SENT] 3, [ERR] 0",
        "Проверил 12 заявок, новых нет",
    ],
)
def test_real_reports_are_not_swallowed(text):
    assert is_autonomous_silence_response(text) is False
