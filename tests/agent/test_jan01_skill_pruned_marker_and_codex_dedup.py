"""jan01: [SKILL_PRUNED] — императивная формулировка + сброс skill_view-кэша в codex-ветке.

Два дефекта из разбора 23.12/31.12:
1. Маркер «content lost in compression» читался моделью как «контент потерян
   навсегда» → она писала «подгрузить не удалось» вместо повторного
   skill_view. Формулировка стала императивной: «call skill_view(name='…')
   again to get it back».
2. Ветка codex app-server compaction (`_compress_context_via_codex_app_server`)
   сбрасывала только file-dedup; после сжатия skill_view возвращал
   {"status":"unchanged","content_returned":false} — ghost-указатель на
   вырезанный ряд. Теперь сбрасывается и skill_view-dedup.
"""
from __future__ import annotations

import inspect

from agent.context_compressor import (
    SKILL_PRUNED_MARKER_PREFIX,
    _extract_pruned_skill_names,
    _skill_pruned_marker,
)


def test_marker_wording_is_imperative():
    marker = _skill_pruned_marker("llm-pool-free-models-ui")
    assert marker.startswith(SKILL_PRUNED_MARKER_PREFIX)
    assert "call skill_view(name='llm-pool-free-models-ui') again" in marker
    assert "content lost" not in marker


def test_marker_still_parses_skill_name():
    marker = _skill_pruned_marker("dashboard-restart-from-gateway-trap")
    assert _extract_pruned_skill_names(marker) == ["dashboard-restart-from-gateway-trap"]


def test_codex_compaction_resets_skill_view_dedup():
    from agent import conversation_compression as cc

    src = inspect.getsource(cc._compress_context_via_codex_app_server)
    assert "reset_skill_view_dedup" in src
    assert "reset_file_dedup" in src
