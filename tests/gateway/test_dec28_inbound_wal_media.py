"""dec28: вложения (фото без подписи) переживают WAL и /q.

Живой дефект 09.12/25.12: сообщение с двумя картинками и пустой подписью
не попало в inbound_wal (record_ingress возвращал None на пустом тексте),
ход убило по idle-timeout, а восстанавливать было нечего — в транскрипте
осталось только превью [:80] из gateway.log. Плюс /q (durable spool) не
хранил media_urls вовсе.

Покрываем:
1. record_ingress пишет media-only сообщение (text="") с media_urls/types;
2. _wid различает два разных фото с одинаковым текстом; текст-only id не
   изменился (обратная совместимость со старыми записями WAL);
3. wid_for_event считает тот же id, что и record_ingress (media входит);
4. enqueue сохраняет media_urls/media_types в спуле;
5. restore_into_runner передаёт их в MessageEvent.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from gateway import inbound_wal
from gateway import queued_prompt_spool as qps
from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource


def _source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="210540672",
        chat_type="dm",
        user_id="210540672",
        user_name="Dmitry",
    )


@pytest.fixture()
def wal(tmp_path, monkeypatch):
    path = tmp_path / "inbound-wal.jsonl"
    monkeypatch.setattr(inbound_wal, "WAL_PATH", path)
    monkeypatch.setenv("HERMES_INBOUND_WAL_TEST", "1")
    return path


def test_record_ingress_accepts_media_only_and_stores_attachments(wal):
    ev = MessageEvent(
        text="",
        message_type=MessageType.PHOTO,
        source=_source(),
        message_id="555",
        media_urls=["/tmp/a.jpg", "/tmp/b.jpg"],
        media_types=["image/jpeg", "image/jpeg"],
    )
    wid = inbound_wal.record_ingress(ev, ev.source)
    assert wid

    records = inbound_wal.read_records(wal)
    assert len(records) == 1
    rec = records[0]
    assert rec["stage"] == "ingress"
    assert rec["id"] == wid
    assert rec["text"] == ""
    assert rec["media_urls"] == ["/tmp/a.jpg", "/tmp/b.jpg"]
    assert rec["media_types"] == ["image/jpeg", "image/jpeg"]


def test_empty_event_without_media_is_still_skipped(wal):
    ev = MessageEvent(text="   ", message_type=MessageType.TEXT, source=_source())
    assert inbound_wal.record_ingress(ev, ev.source) is None
    assert inbound_wal.read_records(wal) == []


def test_wid_text_only_id_unchanged():
    """Старые записи WAL: id текст-only сообщения не должен поменяться."""
    legacy = hashlib.sha256("telegram|210540672|555|hello".encode()).hexdigest()[:24]
    assert inbound_wal._wid("telegram", "210540672", "555", "hello") == legacy
    assert inbound_wal._wid("telegram", "210540672", "555", "hello", []) == legacy
    assert inbound_wal._wid("telegram", "210540672", "555", "hello", None) == legacy


def test_wid_differs_for_different_media_same_text():
    a = inbound_wal._wid("telegram", "210540672", "555", "", ["/tmp/a.jpg"])
    b = inbound_wal._wid("telegram", "210540672", "555", "", ["/tmp/b.jpg"])
    assert a != b


def test_wid_for_event_matches_record_ingress_with_media(wal):
    ev = MessageEvent(
        text="",
        message_type=MessageType.PHOTO,
        source=_source(),
        message_id="556",
        media_urls=["/tmp/c.jpg"],
        media_types=["image/jpeg"],
    )
    wid = inbound_wal.record_ingress(ev, ev.source)
    # Свежая копия события (без metadata-подсказки): пересчёт обязан дать тот же id.
    fresh = MessageEvent(
        text="",
        message_type=MessageType.PHOTO,
        source=_source(),
        message_id="556",
        media_urls=["/tmp/c.jpg"],
        media_types=["image/jpeg"],
    )
    assert inbound_wal.wid_for_event(fresh, fresh.source) == wid


def test_enqueue_persists_media(tmp_path, monkeypatch):
    monkeypatch.setattr(qps, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(
        qps, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl",
    )
    src = _source().to_dict()
    item_id = qps.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="",
        source=src,
        metadata={},
        platform_message_id="777",
        media_urls=["/tmp/photo.jpg"],
        media_types=["image/jpeg"],
    )
    items = qps.pending()
    item = next(i for i in items if i["id"] == item_id)
    assert item["media_urls"] == ["/tmp/photo.jpg"]
    assert item["media_types"] == ["image/jpeg"]


def test_restore_into_runner_passes_media(tmp_path, monkeypatch):
    monkeypatch.setattr(qps, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(
        qps, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl",
    )
    item_id = qps.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="",
        source=_source().to_dict(),
        metadata={},
        platform_message_id="778",
        media_urls=["/tmp/restored.jpg"],
        media_types=["image/jpeg"],
    )

    class _Adapter:
        def __init__(self):
            self.events: list = []

    class _Runner:
        def __init__(self, adapter):
            self.adapter = adapter

        def _adapter_for_source(self, source):
            return self.adapter

        def _enqueue_fifo(self, session_key, event, adapter):
            adapter.events.append(event)

    adapter = _Adapter()
    restored = qps.restore_into_runner(_Runner(adapter))
    assert restored == 1
    assert len(adapter.events) == 1
    ev = adapter.events[0]
    assert ev.media_urls == ["/tmp/restored.jpg"]
    assert ev.media_types == ["image/jpeg"]
    assert (ev.metadata or {}).get("queue_id") == item_id


def test_media_only_item_is_visible_in_pending_json(tmp_path, monkeypatch):
    """Спул-файл — обычный JSON: media лежит рядом с text, ничего не ломает."""
    monkeypatch.setattr(qps, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(
        qps, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl",
    )
    qps.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="",
        source=_source().to_dict(),
        metadata={},
        platform_message_id="779",
        media_urls=["/tmp/x.png"],
        media_types=["image/png"],
    )
    data = json.loads((tmp_path / "queued_prompts.json").read_text(encoding="utf-8"))
    assert data[-1]["media_urls"] == ["/tmp/x.png"]
