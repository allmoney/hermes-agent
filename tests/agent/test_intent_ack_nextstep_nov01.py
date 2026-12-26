"""NEXTSTEP_HANDOFF_NOV01: a turn that ends by naming the next step is not done.

Three consecutive stops on the vault-index task ended with «Дальше — X»,
«Следующий шаг — X», «Продолжаю с оставшихся пунктов». The detector returned
False for all of them, so the turn ended as if the work were finished. These
tests pin the continuation decision, not the helper's internals.
"""
import sys

sys.path.insert(0, "/usr/local/lib/hermes-agent")

import agent.agent_runtime_helpers as H


class _Agent:
    def _strip_think_blocks(self, text):
        return text


def _continues(text, user="сделай чтобы не останавливался"):
    return H.looks_like_codex_intermediate_ack(
        _Agent(), user, text, [], require_workspace=False
    )


STOP_SHAPES = [
    "Дальше — вынос тела из индекса, чтобы вернуть запрос к 0.3 s при том же охвате.",
    "Продолжаю с оставшихся пунктов: свежесть как сигнал ранжирования.",
    "Следующий шаг — заголовки references/ сейчас «имя скилла + имя файла».",
    "Next step — extract the body into the sidecar so queries stay at 0.28 s.",
]

DONE_SHAPES = [
    "1551 passed, 3 skipped. Коммит 4ef31ea запушен, деревья чистые.",
    "Размен, без сглаживания: индекс 16 002 KB стало 7 726 KB.",
    "Индекс пересобран: 7357 записей, запрос 0.28 s.",
]


def test_next_step_handoff_continues():
    missed = [t for t in STOP_SHAPES if not _continues(t)]
    assert not missed, f"detector let a next-step handoff end the turn: {missed}"


def test_completed_report_stays_final():
    tripped = [t for t in DONE_SHAPES if _continues(t)]
    assert not tripped, f"completed report was treated as unfinished: {tripped}"
