"""DEC11_USER_REPLY_WINS: явный reply пользователя побеждает anchor'ы очереди.

Кейс dec11 00:18:56: два inbound'а подряд, ответ уехал под чужой anchor —
`_deliver_queued_first_response` брал `queue_reply_anchor` (или session-level
message_id) вместо сообщения, на которое пользователь нажал «ответ».

Контракт: `user_reply_to` (event.reply_to_message_id) — первый приоритет,
дальше inbound этого хода, потом anchor очереди.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.platforms.base import Platform, SessionSource
from gateway.run import GatewayRunner, _queued_first_reply_anchor


def _runner():
    r = object.__new__(GatewayRunner)
    r._running_agents = {}
    r.config = SimpleNamespace(multiplex_profiles=False)
    return r


def _source():
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="210540672",
        chat_type="private",
        user_id="1",
        message_id="A",
    )


def test_user_reply_beats_everything():
    assert _queued_first_reply_anchor("A", "Q", "B") == "B"


def test_without_user_reply_current_inbound_wins():
    assert _queued_first_reply_anchor("A", "Q") == "A"
    assert _queued_first_reply_anchor("A", "Q", None) == "A"


def test_queue_anchor_is_only_fallback():
    assert _queued_first_reply_anchor(None, "Q", None) == "Q"


@pytest.mark.asyncio
async def test_delivery_quotes_user_reply_target():
    """Внутренняя ветка (reply_to_message_id=None) чтит user_reply_to."""
    r = _runner()
    sent: list[tuple] = []

    class _Adapter:
        def extract_media(self, text):
            return [], text

        async def send(self, chat_id, text, reply_to=None, metadata=None):
            sent.append((chat_id, text, reply_to))
            return SimpleNamespace(success=True, message_id="m1")

    await r._deliver_queued_first_response(
        "готово",
        source=_source(),
        adapter=_Adapter(),
        metadata={"queue_id": "q1", "queue_reply_anchor": "A"},
        event_message_id="A",
        deliver_media=False,
        user_reply_to="B",
    )
    assert sent and sent[0][2] == "B", f"ответ должен цитировать B, получено {sent}"


@pytest.mark.asyncio
async def test_delivery_without_user_reply_keeps_current_anchor():
    r = _runner()
    sent: list[tuple] = []

    class _Adapter:
        def extract_media(self, text):
            return [], text

        async def send(self, chat_id, text, reply_to=None, metadata=None):
            sent.append((chat_id, text, reply_to))
            return SimpleNamespace(success=True, message_id="m1")

    await r._deliver_queued_first_response(
        "готово",
        source=_source(),
        adapter=_Adapter(),
        metadata={"queue_id": "q1", "queue_reply_anchor": "A"},
        event_message_id="A",
        deliver_media=False,
    )
    assert sent and sent[0][2] == "A"
