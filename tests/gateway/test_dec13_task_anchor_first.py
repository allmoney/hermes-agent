"""DEC13_TASK_ANCHOR_FIRST: первый бабл хода из /q цитирует саму задачу.

Живой дефект 18:45:54 (13.12): очередь `8de38eef…` с anchor 193092, но первый
бабл («Продолжаю с того места…») ушёл с `reply_to=182147` — это чужой
reply-контекст, на который пользователь ответил когда-то раньше. Telegram
молча игнорирует reply_to на недоступное сообщение, поэтому бабл пришёл
БЕЗ цитаты, хотя `queued_first`/`commentary:first` в аудите показывали
`requested=182147, applied=true`.

Контракт: `next_message_id` (он же `initial_reply_to_id` стрима) берётся из
`queue_reply_anchor` — pmid СОБСТВЕННОГО сообщения задачи. Чужой
`reply_to_message_id` — только fallback, когда anchor отсутствует.

Это не отменяет DEC11_USER_REPLY_WINS в `_deliver_queued_first_response`:
там `user_reply_to` по-прежнему первый, потому что речь о доставке ответа
ЗАВЕРШЁННОГО хода, а здесь — о цитате НОВОГО хода из очереди.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_queue_anchor_precedes_foreign_reply_context():
    src = (REPO / "gateway" / "run.py").read_text(encoding="utf-8")
    marker = '_queued_item_metadata = getattr(pending_event, "metadata", None) or {}'
    start = src.index(marker)
    block = src[start:start + 900]

    anchor_at = block.index('get("queue_reply_anchor")')
    reply_at = block.index('getattr(pending_event, "reply_to_message_id", None)')
    assert anchor_at < reply_at, (
        "queue_reply_anchor должен стоять первым: иначе первый бабл "
        "цитирует чужой reply-контекст и уходит без цитаты"
    )


def test_patch_marker_present():
    src = (REPO / "gateway" / "run.py").read_text(encoding="utf-8")
    assert "HANDOFF_PATCH_DEC13_TASK_ANCHOR_FIRST" in src


def test_fallback_keeps_own_event_anchor():
    src = (REPO / "gateway" / "run.py").read_text(encoding="utf-8")
    marker = '_queued_item_metadata = getattr(pending_event, "metadata", None) or {}'
    start = src.index(marker)
    assert "or self._reply_anchor_for_event(pending_event)" in src[start:start + 900]
