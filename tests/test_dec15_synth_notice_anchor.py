"""DEC15_SYNTH_NOTICE_NO_STALE_ANCHOR — синтетические уведомления не цитируют
чужое сообщение.

Живой дефект 2026-12-15 07:53: ответ на результат async-делегации ушёл с
reply_to = 203296 — сообщением пользователя, отправленным 16 минут раньше и уже
отвеченным. Механизм: `_inject_watch_notification()` создавал MessageEvent с
`message_id=evt["message_id"]`, а gateway кладёт туда pmid сессионного origin
(последнее реальное сообщение пользователя), и `_build_process_event_source()`
возвращает тот же origin как source. В итоге и event, и source несли один и тот
же устаревший id, а сборка метаданных для ответа брала
`reply_to_message_id or source.message_id`.

Тест статический: функция живёт методом в 15-тысячестрочном GatewayRunner, и
поднять её в изоляции дороже, чем проверить форму патча. Проверяем ровно то,
что регрессия вернёт: (1) маркер на месте, (2) message_id события больше не
берётся из evt напрямую, (3) при совпадении с source.message_id обнуляются оба.
"""
from __future__ import annotations

import re
from pathlib import Path

RUN_PY = Path("/usr/local/lib/hermes-agent/gateway/run.py")
MARKER = "DEC15_SYNTH_NOTICE_NO_STALE_ANCHOR"


def _src() -> str:
    return RUN_PY.read_text(encoding="utf-8")


def test_marker_present() -> None:
    assert MARKER in _src(), "патч DEC15_SYNTH_NOTICE_NO_STALE_ANCHOR потерян"


def test_event_message_id_no_longer_reads_evt_directly() -> None:
    src = _src()
    # точка входа синтетических уведомлений — единственная, где раньше стояло
    # `message_id=str(evt.get("message_id") or "").strip() or None`
    assert 'message_id=str(evt.get("message_id") or "").strip() or None' not in src
    assert "message_id=_notice_mid" in src


def test_stale_origin_id_is_dropped_from_source_too() -> None:
    src = _src()
    idx = src.index(MARKER)
    block = src[idx: idx + 2000]
    # сравнение с source.message_id и обнуление source — иначе ответ всё равно
    # получит якорь через fallback `reply_to_message_id or source.message_id`
    assert 'getattr(source, "message_id", "")' in block
    assert "dataclasses.replace(source, message_id=None)" in block
    # и оба обнуления происходят до создания события
    assert block.index("message_id=None") < block.index("synth_event = MessageEvent")


def test_distinct_triggering_id_is_kept() -> None:
    """Уведомление с собственным (не origin) id должно сохранить якорь."""
    src = _src()
    idx = src.index(MARKER)
    block = src[idx: idx + 2000]
    assert re.search(
        r"_notice_mid\s*=\s*str\(evt\.get\(\"message_id\"\)", block
    ), "исходный id события должен читаться, а не затираться всегда"


def test_patch_registered_in_gate() -> None:
    gate = Path("/root/.hermes/scripts/check-bundled-patches.sh").read_text(encoding="utf-8")
    assert "gateway_run.py.dec15-synth-notice-anchor" in gate
    assert MARKER in gate
