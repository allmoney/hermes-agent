"""Reply anchor carried by metadata (dec10).

Fallback/final sends in ``gateway/stream_consumer.py`` pass
``metadata=self._metadata_for_send(...)`` WITHOUT ``reply_to=`` — the anchor
lives only in ``metadata["reply_to_message_id"]``.  The adapter used to honour
that metadata anchor only for DM-topic sends, so every fallback final went out
unquoted (owner complaint: first message of a new task had no quote).

These tests pin the contract: metadata-only anchor must reach Telegram on both
the rich (``sendRichMessage`` → ``reply_parameters``) and legacy
(``send_message`` → ``reply_to_message_id``) paths.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


RICH = "## Table\n\n| a | b |\n|---|---|\n| 1 | 2 |"
PLAIN = "Обычный ответ без rich-разметки"


def _make_adapter():
    config = PlatformConfig(enabled=True, token="fake-token", extra={"rich_messages": True})
    adapter = TelegramAdapter(config)
    bot = MagicMock()
    bot.do_api_request = AsyncMock(return_value=SimpleNamespace(message_id=123))
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))
    bot.send_chat_action = AsyncMock()
    bot.send_message_draft = AsyncMock(return_value=True)
    bot.edit_message_text = AsyncMock(return_value=MagicMock(message_id=1))
    bot.delete_message = AsyncMock(return_value=True)
    adapter._bot = bot
    return adapter


@pytest.mark.asyncio
async def test_rich_send_uses_metadata_anchor():
    adapter = _make_adapter()
    result = await adapter.send("12345", RICH, metadata={"reply_to_message_id": "777"})

    assert result.success is True
    call = adapter._bot.do_api_request.call_args
    assert call.args[0] == "sendRichMessage"
    assert call.kwargs["api_kwargs"]["reply_parameters"] == {"message_id": 777}
    adapter._bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_send_uses_metadata_anchor():
    adapter = _make_adapter()
    result = await adapter.send("12345", PLAIN, metadata={"reply_to_message_id": 777})

    assert result.success is True
    adapter._bot.do_api_request.assert_not_called()
    kwargs = adapter._bot.send_message.call_args.kwargs
    assert kwargs.get("reply_to_message_id") == 777


@pytest.mark.asyncio
async def test_explicit_reply_to_wins_over_metadata():
    adapter = _make_adapter()
    await adapter.send("12345", RICH, reply_to="888", metadata={"reply_to_message_id": "777"})

    call = adapter._bot.do_api_request.call_args
    assert call.kwargs["api_kwargs"]["reply_parameters"] == {"message_id": 888}


@pytest.mark.asyncio
async def test_no_anchor_no_reply_parameters():
    adapter = _make_adapter()
    await adapter.send("12345", RICH)

    call = adapter._bot.do_api_request.call_args
    assert "reply_parameters" not in call.kwargs["api_kwargs"]
