"""DEC11: ответ завершённого turn'а не цитирует следующую задачу очереди.

Регресс (dec11 05:06): сообщение «Подтверждаю…» ушло как реплай на задачу
«до перезагрузки было 8 задач…», которую ещё никто не обрабатывал. Текст
принадлежит ЗАВЕРШЁННОМУ turn'у, а anchor брался у следующего элемента
очереди. Фикс: suppress_reply=True — bubble уходит без цитаты, свой anchor
следующая задача поставит сама.
"""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.run import GatewayRunner, _queued_first_reply_anchor


class _Adapter:
    def __init__(self):
        self.calls = []

    def extract_media(self, text):
        return [], text

    async def send(self, chat_id, content, **kwargs):
        self.calls.append({"chat_id": chat_id, "content": content, **kwargs})
        return SimpleNamespace(success=True)


def _runner():
    return object.__new__(GatewayRunner)


def _source():
    return SimpleNamespace(chat_id="210540672", message_id="200495")


def _deliver(**overrides):
    adapter = _Adapter()
    kwargs = dict(
        metadata={
            "queue_id": "45aaf138",
            "queue_reply_anchor": "200497",
            "telegram_reply_to_message_id": "200497",
            "reply_to_message_id": "200497",
        },
        event_message_id="200497",
        deliver_media=False,
        reply_to_message_id="200497",
    )
    kwargs.update(overrides)
    asyncio.run(
        _runner()._deliver_queued_first_response(
            "Подтверждаю — и на этот раз не только процесс свежий…",
            source=_source(),
            adapter=adapter,
            **kwargs,
        )
    )
    return adapter


def test_suppress_reply_drops_anchor_and_metadata_route():
    adapter = _deliver(suppress_reply=True)
    assert len(adapter.calls) == 1
    call = adapter.calls[0]
    assert not call.get("reply_to"), f"unexpected quote: {call.get('reply_to')!r}"
    meta = call.get("metadata") or {}
    for key in ("telegram_reply_to_message_id", "reply_to_message_id", "message_id"):
        assert key not in meta, f"{key} still routes the bubble to the follow-up"


def test_without_suppress_reply_anchor_is_kept():
    adapter = _deliver()
    assert adapter.calls[0]["reply_to"] == "200497"


def test_current_anchor_wins_over_queue_anchor():
    """Очередь A + новый inbound B → ответ цитирует B, а не A."""
    adapter = _deliver(
        metadata={
            "queue_id": "45aaf138",
            "queue_reply_anchor": "200497",
            "telegram_reply_to_message_id": "200497",
        },
        event_message_id="200497",
        reply_to_message_id="200600",
    )
    assert adapter.calls[0]["reply_to"] == "200600"


def test_queue_anchor_used_only_as_fallback():
    """Нет текущего anchor'а → fallback на queue_reply_anchor."""
    adapter = _deliver(
        metadata={"queue_id": "45aaf138", "queue_reply_anchor": "200497"},
        event_message_id=None,
        reply_to_message_id=None,
    )
    assert adapter.calls[0]["reply_to"] == "200497"


def test_internal_fallback_prefers_event_over_queue_anchor():
    """Внутренняя ветка без явного reply_to: текущий inbound важнее очереди."""
    adapter = _deliver(
        metadata={
            "queue_id": "45aaf138",
            "queue_reply_anchor": "200497",
            "telegram_reply_to_message_id": "200497",
        },
        event_message_id="200600",
        reply_to_message_id=None,
    )
    assert adapter.calls[0]["reply_to"] == "200600"


def test_call_site_prefers_current_inbound_anchor():
    """Call-site: текущий inbound B побеждает anchor очереди A."""
    assert _queued_first_reply_anchor("200600", "200497") == "200600"
    assert _queued_first_reply_anchor(None, "200497") == "200497"
    assert _queued_first_reply_anchor(None, None) is None
