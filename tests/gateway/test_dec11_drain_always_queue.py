"""DEC11_DRAIN_ALWAYS_QUEUE: во время drain сообщение не теряется.

Раньше `_queue_during_drain_enabled` возвращал True только для режимов
queue/steer, а `interrupt` (дефолт) **отбрасывал** входящие в окне
restart/stop: «interrupt mode drops them». Окно короткое, но потеря
необратима — серия «не попали в очередь» пришлась ровно на рестарты
(dec11 14:08/14:21).

Контракт: в drain ставим durable ВСЕГДА; boot-drain вернёт элемент.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.platforms.base import MessageEvent, MessageType, Platform, SessionSource
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL


def _runner(*, draining=False, restart=False):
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
    return r, _AGENT_PENDING_SENTINEL


def _event(text="задача"):
    source = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="210540672",
        chat_type="private",
        user_id="1",
    )
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id="200713")


@pytest.mark.parametrize("draining,restart", [(True, False), (False, True), (True, True)])
def test_drain_or_restart_always_queues(draining, restart):
    r, _ = _runner(draining=draining, restart=restart)
    assert r._queue_during_drain_enabled() is True


def test_idle_gateway_keeps_legacy_behaviour():
    """Без drain/restart ничего не меняется: interrupt-режим не форсит очередь."""
    r, _ = _runner()
    assert r._queue_during_drain_enabled() is False


def test_busy_handler_during_drain_enqueues_durably(monkeypatch):
    """Сам обработчик: drain + interrupt -> durable FIFO, а не отказ."""
    r, _ = _runner(draining=True)
    queued = []
    monkeypatch.setattr(
        r, "_queue_or_replace_pending_event",
        lambda key, ev: queued.append((key, ev)), raising=False,
    )
    sent = []

    class _Adapter:
        def __init__(self):
            self._pending_messages = {}
            self.config = SimpleNamespace(extra={})

        async def _send_with_retry(self, **kw):
            sent.append(kw)
            return SimpleNamespace(success=True, message_id="1")

    r._adapter_for_source = lambda _src: _Adapter()
    r._reply_anchor_for_event = lambda _ev: None
    r._thread_metadata_for_source = lambda _src, _anchor: {}
    r._status_action_gerund = lambda: "restarting"

    import asyncio
    handled = asyncio.run(r._handle_active_session_busy_message(_event(), "sess"))
    assert handled is True
    assert queued, "drain-путь обязан поставить сообщение в durable очередь"
    assert sent, "пользователю должен уйти ack «queued for the next turn»"
