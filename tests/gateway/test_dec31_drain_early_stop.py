"""DEC31_DRAIN_EARLY_STOP: drain-проверка до RAM-веток + восстановление после рестарта.

Дыра (31.12): в ``_handle_message`` быстрый путь занятой сессии сначала
обрабатывал фото-merge, telegram-grace и PENDING_SENTINEL — все три пишут
только в ``adapter._pending_messages`` (RAM). Проверка ``self._draining``
стояла ПОСЛЕ них, поэтому в окне остановки сообщение оставалось в памяти и
исчезало вместе с процессом.

Контракт:
  1) в drain проверка идёт до фото/grace/sentinel-веток;
  2) запись в durable-спул переживает «новый экземпляр шлюза»:
     текст и фото (media_urls/media_types) возвращаются restore_into_runner.
"""
from __future__ import annotations

import inspect
import json

import gateway.queued_prompt_spool as spool
from gateway.run import GatewayRunner

KEY = "agent:main:telegram:dm:210540672"


class _Adapter:
    def __init__(self):
        self._pending_messages = {}


class _Runner:
    """Минимальный «новый экземпляр шлюза» для restore_into_runner."""

    def __init__(self):
        self.session_store = None
        self._session_db = None
        self.adapter = _Adapter()
        self.enqueued = []

    def _adapter_for_source(self, source):
        return self.adapter

    def _enqueue_fifo(self, session_key, event, adapter):
        self.enqueued.append((session_key, event, adapter))
        adapter._pending_messages[session_key] = event


def _source():
    return {
        "platform": "telegram",
        "chat_id": "210540672",
        "chat_type": "dm",
        "user_id": "1",
        "thread_id": None,
        "message_id": "200713",
    }


def _isolate(tmp_path):
    p = tmp_path / "queued_prompts.json"
    p.write_text("[]", encoding="utf-8")
    spool._path = lambda: p
    spool._started.clear()
    return p


def test_drain_write_then_new_gateway_instance_restores_text_and_photo(tmp_path):
    """Запись в drain → новый процесс → текст и фото на месте."""
    p = _isolate(tmp_path)

    # 1) drain-запись — ровно то, что делает _enqueue_fifo в drain-ветке.
    text_id = spool.enqueue(
        session_key=KEY,
        text="сделай отчёт по турам",
        source=_source(),
        metadata={"queue_id": "t" * 32},
        platform_message_id="200713",
    )
    photo_id = spool.enqueue(
        session_key=KEY,
        text="",
        source=_source(),
        metadata={"queue_id": "p" * 32},
        platform_message_id="200714",
        media_urls=["/root/.hermes/media/photo-200714.jpg"],
        media_types=["image/jpeg"],
    )
    assert text_id and photo_id and text_id != photo_id
    items = json.loads(p.read_text(encoding="utf-8"))
    assert len(items) == 2

    # 2) новый экземпляр шлюза после рестарта
    spool._started.clear()
    runner = _Runner()
    restored = spool.restore_into_runner(runner)

    # 3) оба элемента вернулись; текст и вложение целы
    assert restored == 2
    events = [e for _, e, _ in runner.enqueued]
    texts = [e.text for e in events]
    assert "сделай отчёт по турам" in texts
    photo = next(e for e in events if e.media_urls)
    assert list(photo.media_urls) == ["/root/.hermes/media/photo-200714.jpg"]
    assert list(photo.media_types) == ["image/jpeg"]


def test_drain_check_precedes_memory_only_branches():
    """Wiring-замок: drain-проверка стоит ДО фото/grace/sentinel-веток."""
    src = inspect.getsource(GatewayRunner._handle_message)
    assert "DEC31_DRAIN_EARLY_STOP" in src
    drain_at = src.index("DEC31_DRAIN_EARLY_STOP")
    photo_at = src.index("if event.message_type == MessageType.PHOTO:")
    grace_at = src.index("HERMES_TELEGRAM_FOLLOWUP_GRACE_SECONDS")
    sentinel_at = src.index("_AGENT_PENDING_SENTINEL", drain_at)
    assert drain_at < photo_at, "drain-проверка должна идти до фото-merge"
    assert drain_at < grace_at, "drain-проверка должна идти до telegram-grace"
    assert drain_at < sentinel_at, "drain-проверка должна идти до sentinel-ветки"
