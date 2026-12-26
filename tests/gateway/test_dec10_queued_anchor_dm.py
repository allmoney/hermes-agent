"""DEC10: queued first response must quote ITS OWN message, not a neighbour.

Owner report (dec10): the answer to a queued task arrived quoting the message
of a *different* task, and the first message of a new task arrived unquoted.

Two defects pinned here:

1. ``_deliver_queued_first_response`` was called with
   ``reply_to_message_id=event_message_id`` — the outer/already-completed
   turn's id.  On mixed delayed/restored paths that id is stale, so the answer
   quoted a neighbouring task.  The queued item's persisted anchor must win.
2. ``_queued_delivery_args`` wrote ``telegram_reply_to_message_id`` only when
   ``thread_id`` was set.  In an ordinary DM ``thread_id`` is None, so the
   metadata anchor was dropped and every fallback/final send went out unquoted.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.run import GatewayRunner
from gateway.session import SessionSource


def _source(platform=Platform.TELEGRAM, thread_id=None):
    return SessionSource(
        platform=platform,
        chat_id="210540672",
        chat_type="dm",
        thread_id=thread_id,
    )


def _runner():
    runner = object.__new__(GatewayRunner)
    runner._thread_metadata_for_source = lambda source, anchor=None: (
        {"thread_id": source.thread_id} if source.thread_id else {}
    )
    runner._reply_anchor_for_event = lambda event: event.message_id
    runner._deliver_media_from_response = AsyncMock(return_value=None)
    return runner


def _event(mid="199882", anchor="199882", source=None):
    return MessageEvent(
        text="а чтобы никогда не терялись задачи, которые я отправляю",
        message_type=MessageType.TEXT,
        source=source or _source(),
        message_id=mid,
        metadata={"queue_reply_anchor": anchor} if anchor else {},
    )


def test_queued_delivery_args_plain_dm_carries_telegram_anchor():
    runner = _runner()
    _, metadata, anchor = runner._queued_delivery_args(
        _event(), source=_source(), event_message_id="199879"
    )

    assert anchor == "199882"
    assert metadata["telegram_reply_to_message_id"] == "199882"
    assert metadata["queue_reply_anchor"] == "199882"


def test_queued_delivery_args_keeps_telegram_key_off_other_platforms():
    runner = _runner()
    _, metadata, anchor = runner._queued_delivery_args(
        _event(source=_source(platform=Platform.DISCORD)),
        source=_source(platform=Platform.DISCORD),
        event_message_id="199879",
    )

    assert anchor == "199882"
    assert "telegram_reply_to_message_id" not in metadata


def _adapter():
    return SimpleNamespace(
        name="test",
        extract_media=BasePlatformAdapter.extract_media,
        extract_images=BasePlatformAdapter.extract_images,
        send=AsyncMock(return_value=SendResult(success=True, message_id="200300")),
        send_multiple_images=AsyncMock(return_value=None),
    )


@pytest.mark.asyncio
async def test_first_response_quotes_queue_item_anchor_not_outer_event():
    runner = _runner()
    adapter = _adapter()
    metadata = {"queue_id": "cef117dc2c9b4611bf8e827b04cf98d8", "queue_reply_anchor": "199882"}

    await GatewayRunner._deliver_queued_first_response(
        runner,
        "текст ответа",
        source=_source(),
        adapter=adapter,
        metadata=metadata,
        event_message_id="199882",
        reply_to_message_id=None,
    )

    adapter.send.assert_awaited_once()
    assert adapter.send.call_args.kwargs["reply_to"] == "199882"


@pytest.mark.asyncio
async def test_first_response_without_queue_id_does_not_invent_anchor():
    runner = _runner()
    adapter = _adapter()

    await GatewayRunner._deliver_queued_first_response(
        runner,
        "текст ответа",
        source=_source(),
        adapter=adapter,
        metadata={},
        event_message_id="199882",
        reply_to_message_id=None,
    )

    adapter.send.assert_awaited_once()
    assert "reply_to" not in adapter.send.call_args.kwargs


def test_audit_applied_understands_rich_dict_result(monkeypatch):
    import gateway.tg_anchor_audit as audit

    records = []
    monkeypatch.setattr(audit, "_append", records.append)

    audit.audit_applied(
        "210540672",
        199882,
        {"message_id": 200302, "reply_to_message": {"message_id": 199882}},
    )

    assert len(records) == 1
    assert records[0]["kind"] == "applied"
    assert records[0]["applied"] is True
    assert records[0]["message_id"] == "200302"
