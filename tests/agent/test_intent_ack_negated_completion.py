"""Narrow negation contract: handoffs do not suppress independent cues."""
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import looks_like_codex_intermediate_ack


def detect(text, require_workspace=False):
    return looks_like_codex_intermediate_ack(
        SimpleNamespace(_strip_think_blocks=lambda s: s),
        'Проверь', text, [], require_workspace=require_workspace,
    )


@pytest.mark.parametrize('text', [
    'Перезапуск подтверждён. Проверки пройдены. Больше ничего делать не нужно.',
    'Все проверки прошли; незавершённых действий не осталось.',
    'Команд больше не надо. Тесты прошли.',
    'Повторно запускать тесты не буду: результат уже проверен.',
    'Свежая проверка: тесты прошли. Временный скрипт удалён сразу после применения, изменений не осталось.',
    'Верификация выполнена сейчас: тесты прошли, блокеров нет.',
    'Решение остаётся за вами. Жду вашего ответа.',
])
def test_completed_report_or_cueless_handoff_is_not_ack(text):
    assert not detect(text)


@pytest.mark.parametrize('cue', ['нужно', 'надо', 'осталось', 'остались', 'остаётся', 'остается'])
def test_local_negated_obligation_is_not_ack(cue):
    assert not detect(f'Проверка tests/test_ack.py завершена. Действий не {cue}.')


@pytest.mark.parametrize('cue', ['нужно', 'надо', 'осталось', 'остались', 'остаётся', 'остается'])
@pytest.mark.parametrize('separator', ['. ', '; ', '\n'])
def test_affirmative_obligation_after_negation_remains_visible(cue, separator):
    assert detect(f'Повторной проверки не {cue}{separator}Нужно проверить tests/test_ack.py.')


@pytest.mark.parametrize('text', [
    'Нужно проверить индекс, запускаю тесты.',
    'Тесты прошли. Теперь проверю индекс.',
    'Осталось исправить тесты.',
    'Перезапускать сервис не нужно. Проверю журнал.',
    'После проверки запущу тесты.',
    'Решение остаётся за вами. Пока проверю логи.',
    'После выполнения напиши готово. Сейчас проверяю индекс.',
    # Deliberate trade-off: narrow mode does NOT mask handoff clauses.
    'После выполнения напиши «готово» — проверю новый процесс.',
    'После выполнения сообщите готово — запущу тесты.',
    'Решения остаются за вами, ответьте текстом. Некоторые записи остались непроверенными.',
    'Решение остаётся за вами. Нужно проверить индекс.',
    'Нужно проверить индекс. Решение остаётся за вами.',
    'После выполнения напиши готово. Нужно проверить индекс.',
])
def test_real_action_or_unmasked_handoff_cue_continues(text):
    assert detect(text)


def test_workspace_requirement_is_preserved():
    assert not detect('Не нужно повторять. Проверю журнал.', require_workspace=True)
    assert detect('Не нужно повторять. Проверю repo tests/test_ack.py.', require_workspace=True)
