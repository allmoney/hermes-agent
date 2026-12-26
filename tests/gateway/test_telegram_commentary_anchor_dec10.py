"""DEC10: первый видимый бабл хода обязан цитировать сообщение-задачу.

Регресс: первое сообщение новой задачи (`Понял задачу: …`) уходило как
interim commentary через `_send_commentary()`, который не передаёт `reply_to`
вовсе; для обычного Telegram DM `metadata` тоже `None` (весь
`_status_thread_metadata` строится только при наличии thread_id), поэтому
якорь терялся на первом же сообщении — до любых fallback-веток.

Фикс: `_send_commentary` передаёт `reply_to=self._initial_reply_to_id`, пока в
ходе не доставлено ни одного бабла. Второй и последующие комментарии НЕ
цитируют — иначе вся лента превращается в цитаты одного сообщения.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig


def _adapter():
    adapter = MagicMock()
    adapter.send = AsyncMock(
        return_value=SimpleNamespace(success=True, message_id="msg_1")
    )
    adapter.edit_message = AsyncMock(return_value=SimpleNamespace(success=True))
    adapter.MAX_MESSAGE_LENGTH = 4096
    return adapter


async def _run(consumer):
    consumer.finish()
    await consumer.run()


@pytest.mark.asyncio
async def test_first_commentary_quotes_task_message():
    """Первый бабл хода цитирует сообщение, в котором поставлена задача."""
    adapter = _adapter()
    consumer = GatewayStreamConsumer(
        adapter,
        "chat_123",
        StreamConsumerConfig(edit_interval=0.01, buffer_threshold=5),
        initial_reply_to_id="199999",
    )
    consumer.on_commentary("Понял задачу: current_disabled намеренно отбрасывается.")
    await _run(consumer)

    assert adapter.send.call_args.kwargs.get("reply_to") == "199999"


@pytest.mark.asyncio
async def test_second_commentary_does_not_quote():
    """Последующие комментарии не цитируют — иначе лента из одних цитат."""
    adapter = _adapter()
    consumer = GatewayStreamConsumer(
        adapter,
        "chat_123",
        StreamConsumerConfig(edit_interval=0.01, buffer_threshold=5),
        initial_reply_to_id="199999",
    )
    consumer.on_commentary("Первый статус.")
    consumer.on_commentary("Второй статус.")
    await _run(consumer)

    sends = [c for c in adapter.send.call_args_list if "статус" in c.kwargs.get("content", "")]
    assert len(sends) >= 2
    assert sends[0].kwargs.get("reply_to") == "199999"
    assert sends[1].kwargs.get("reply_to") is None


@pytest.mark.asyncio
async def test_commentary_without_anchor_stays_unquoted():
    """Без initial_reply_to_id reply_to не выдумывается."""
    adapter = _adapter()
    consumer = GatewayStreamConsumer(
        adapter,
        "chat_123",
        StreamConsumerConfig(edit_interval=0.01, buffer_threshold=5),
    )
    consumer.on_commentary("Просто статус.")
    await _run(consumer)

    assert adapter.send.call_args.kwargs.get("reply_to") is None
