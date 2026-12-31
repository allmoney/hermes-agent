"""DEC31_DRAIN_*: в drain сообщения не теряются даже без адаптера.

Три дыры, найденные 31.12 при разборе drain-путей:

1. ``DEC31_DRAIN_BUSY_NO_ADAPTER`` — busy-handler в drain при
   ``adapter is None`` отвечал ``return True`` ДО записи в durable-спул:
   сообщение подтверждалось пользователю и молча исчезало.
2. ``DEC31_DRAIN_PHOTO_DURABLE`` — фото/медиа в drain уходили в RAM-merge
   head-слота (``merge_pending_message_event``), а слот не переживает
   рестарт процесса. В drain — отдельный durable-элемент FIFO.
3. ``DEC31_DRAIN_SENTINEL_DURABLE`` — ветка PENDING_SENTINEL без адаптера
   теряла текст (merge работал только с живым адаптером).
"""
from __future__ import annotations

import asyncio
import inspect
from unittest.mock import MagicMock

from gateway.platforms.base import MessageEvent, MessageType, Platform, SessionSource
from gateway.run import GatewayRunner


def _runner(*, draining: bool = True, restart: bool = False):
    r = object.__new__(GatewayRunner)
    r._draining = draining
    r._restart_requested = restart
    r._busy_input_mode = "interrupt"
    r._busy_text_mode = "interrupt"
    r._running_agents = {}
    r._running_agents_ts = {}
    r._pending_messages = {}
    r._busy_ack_ts = {}
    r.adapters = {}
    r.config = MagicMock()
    r.config.group_sessions_per_user = True
    r.config.thread_sessions_per_user = False
    r.hooks = MagicMock()
    r.hooks.emit = MagicMock()
    r.pairing_store = MagicMock()
    r.pairing_store.is_approved.return_value = True
    r._is_user_authorized = lambda _s: True
    return r


def _event(text: str = "задача", mtype: MessageType = MessageType.TEXT, media=None):
    source = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="210540672",
        chat_type="private",
        user_id="1",
    )
    ev = MessageEvent(text=text, message_type=mtype, source=source, message_id="200713")
    if media:
        ev.media_urls = list(media)
        ev.media_types = ["image/jpeg"] * len(media)
    return ev


def test_busy_handler_drain_without_adapter_queues_durably(monkeypatch):
    """drain + adapter=None: busy-handler обязан писать в durable-спул."""
    r = _runner(draining=True)
    queued = []
    monkeypatch.setattr(
        r, "_queue_or_replace_pending_event",
        lambda key, ev: queued.append((key, ev)), raising=False,
    )
    r._adapter_for_source = lambda _src: None

    handled = asyncio.run(r._handle_active_session_busy_message(_event(), "sess"))

    assert handled is True
    assert queued and queued[0][0] == "sess"
    assert queued[0][1].text == "задача"


def test_drain_photo_goes_to_durable_fifo_not_ram_merge(monkeypatch):
    """В drain фото не мерджится в RAM-слот — уходит элементом FIFO."""
    r = _runner(draining=True)
    adapter = MagicMock()
    adapter._pending_messages = {
        "sess": _event("old", MessageType.PHOTO, ["/tmp/a.jpg"])
    }
    r._adapter_for_source = lambda _src: adapter
    enq = []
    monkeypatch.setattr(
        r, "_enqueue_fifo",
        lambda key, ev, ad: enq.append((key, ev, ad)), raising=False,
    )
    monkeypatch.setattr(r, "_queue_depth", lambda *a, **k: 0, raising=False)

    ev = _event("", MessageType.PHOTO, ["/tmp/b.jpg"])
    r._queue_or_replace_pending_event("sess", ev)

    assert enq and enq[0][0] == "sess"
    assert adapter._pending_messages["sess"].media_urls == ["/tmp/a.jpg"]


def test_not_draining_photo_merge_semantics_intact(monkeypatch):
    """Без drain фото-бурст по-прежнему склеивается в head-слот (RAM)."""
    r = _runner(draining=False)
    adapter = MagicMock()
    adapter._pending_messages = {
        "sess": _event("old", MessageType.PHOTO, ["/tmp/a.jpg"])
    }
    r._adapter_for_source = lambda _src: adapter
    enq = []
    monkeypatch.setattr(
        r, "_enqueue_fifo",
        lambda key, ev, ad: enq.append((key, ev, ad)), raising=False,
    )

    r._queue_or_replace_pending_event("sess", _event("", MessageType.PHOTO, ["/tmp/b.jpg"]))

    assert not enq, "вне drain фото обязано мерджиться в слот, не в FIFO"
    assert adapter._pending_messages["sess"].media_urls == ["/tmp/a.jpg", "/tmp/b.jpg"]


def test_photo_drain_marker_wired():
    """Wiring-замок: гард drain в _queue_or_replace_pending_event на месте."""
    src = inspect.getsource(GatewayRunner._queue_or_replace_pending_event)
    assert "DEC31_DRAIN_PHOTO_DURABLE" in src
    assert 'getattr(self, "_draining", False)' in src


def test_sentinel_branch_falls_back_to_durable_queue():
    """Wiring-замок: sentinel + нет адаптера → _queue_or_replace_pending_event."""
    src = inspect.getsource(GatewayRunner._handle_message)
    assert "DEC31_DRAIN_SENTINEL_DURABLE" in src
    idx = src.index("DEC31_DRAIN_SENTINEL_DURABLE")
    tail = src[idx:idx + 500]
    assert "self._queue_or_replace_pending_event(_quick_key, event)" in tail
