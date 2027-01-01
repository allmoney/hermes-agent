"""JAN01: ответ завершившегося хода без своего anchor'а уходит БЕЗ цитаты.

Живой случай 01.01 14:57 (чат 210540672): ход обслуживал восстановленный
элемент durable-очереди без pmid («сгенерируй новый и включи крон», created
13:22). В очереди уже стоял следующий элемент — «тут цитируешь не то
сообщение…» (224404), и флаш первого ответа процитировал ЕГО:

    {"kind":"request","requested":"224404",
     "origin":"queued_first(queue_id='705f536e…',anchor='224404',event_mid='224404')"}

То есть `event_message_id or _queued_delivery_anchor` подставил anchor
СЛЕДУЮЩЕГО элемента, когда у завершившегося хода своего id не было.
Контракт (DEC16): нет своего anchor'а — сообщение уходит без цитаты.
JAN01: pending anchor больше не fallback вовсе; при пустом своём anchor'е
включается suppress_reply, иначе helper внутри себя снова возьмёт
queue_reply_anchor из metadata.

Маркер реестра bundled-патчей: JAN01_NO_NEIGHBOUR_ANCHOR (check-bundled-patches.sh).
"""

import asyncio
import inspect
from types import SimpleNamespace

from gateway.run import GatewayRunner, _queued_item_reply_anchor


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
    return SimpleNamespace(chat_id="210540672", message_id=None)


def _deliver(**overrides):
    adapter = _Adapter()
    kwargs = dict(
        metadata={
            "queue_id": "705f536e2ada4875a2a33372eb767684",
            "queue_reply_anchor": "224404",
            "telegram_reply_to_message_id": "224404",
            "reply_to_message_id": "224404",
        },
        event_message_id=None,
        deliver_media=False,
        reply_to_message_id=None,
    )
    kwargs.update(overrides)
    asyncio.run(
        _runner()._deliver_queued_first_response(
            "Это сообщение снова пришло из durable-очереди без цитаты…",
            source=_source(),
            adapter=adapter,
            **kwargs,
        )
    )
    return adapter


def test_own_anchor_absent_means_no_quote_even_with_pending_anchor():
    """event_message_id=None и pending 224404 → адресат не подставляется."""
    own = _queued_item_reply_anchor(None, None)
    assert own is None
    adapter = _deliver(reply_to_message_id=own, suppress_reply=own is None)
    call = adapter.calls[0]
    assert not call.get("reply_to"), f"unexpected quote: {call.get('reply_to')!r}"
    meta = call.get("metadata") or {}
    for key in ("telegram_reply_to_message_id", "reply_to_message_id", "message_id"):
        assert key not in meta, f"{key} still routes the bubble to the next item"


def test_user_explicit_reply_survives_without_own_anchor():
    """Явный reply пользователя — исключение: он сам указал адресата."""
    own = _queued_item_reply_anchor(None, "224500")
    assert own == "224500"
    adapter = _deliver(reply_to_message_id=own, suppress_reply=own is None)
    assert adapter.calls[0]["reply_to"] == "224500"


def test_own_anchor_still_quotes_when_present():
    own = _queued_item_reply_anchor("223218", None)
    assert own == "223218"
    adapter = _deliver(reply_to_message_id=own, suppress_reply=own is None)
    assert adapter.calls[0]["reply_to"] == "223218"


def test_wiring_has_no_neighbour_fallback():
    """Проводка: anchor следующего элемента не участвует в выборе цитаты."""
    import gateway.run as run_module

    source = inspect.getsource(run_module)
    assert "event_message_id or _queued_delivery_anchor" not in source
    assert "_first_own_anchor = _queued_item_reply_anchor(" in source
    assert source.count("suppress_reply=_first_own_anchor is None") >= 2
