#!/usr/bin/env python3
"""OCT14_PMID_DEDUP — permanent regression test.

The durable /q spool must persist the inbound platform message id as a
TOP-LEVEL item field (outside ``source``/``metadata``), and
``restore_into_runner`` must re-attach it as ``queue_platform_message_id`` so
run.py can stamp it onto the persisted transcript row. Without this the row's
``platform_message_id`` stays NULL, ``has_platform_message_id()`` never
matches, and a re-injected turn is persisted again as a brand-new task —
which is exactly how already-answered queue tasks got worked over and over
("third lap").
"""
import json

from gateway import queued_prompt_spool as spool


class _Adapter:
    pass


class _Runner:
    def __init__(self):
        self.adapter = _Adapter()
        self.events = []

    def _adapter_for_source(self, source):
        return self.adapter if source.platform.value == "telegram" else None

    def _enqueue_fifo(self, session_key, event, adapter):
        self.events.append(event)


def test_enqueue_stores_top_level_platform_message_id(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(spool, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl")
    spool.enqueue(
        session_key="agent:main:telegram:dm:999",
        text="test task",
        source={"platform": "telegram", "chat_id": "999", "message_id": "555111"},
        metadata={"queue_id": "testqid0001"},
        platform_message_id="555111",
    )
    items = json.loads((tmp_path / "queued_prompts.json").read_text())
    it = items[0]
    assert it.get("platform_message_id") == "555111"
    assert "platform_message_id" not in it["source"]
    assert "platform_message_id" not in it["metadata"]
    assert it["metadata"].get("queue_reply_anchor") == "555111"


def test_enqueue_derives_pmid_from_source_message_id(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(spool, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl")
    spool.enqueue(
        session_key="agent:main:telegram:dm:999",
        text="derived task",
        source={"platform": "telegram", "chat_id": "999", "message_id": "555222"},
        metadata={"queue_id": "testqid0002"},
    )
    items = json.loads((tmp_path / "queued_prompts.json").read_text())
    assert items[0].get("platform_message_id") == "555222"


def test_restore_reattaches_pmid_and_skips_served(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    monkeypatch.setattr(spool, "_audit_path", lambda: tmp_path / "queued_prompts.audit.jsonl")
    spool.enqueue(
        session_key="agent:main:telegram:dm:999",
        text="test task",
        source={"platform": "telegram", "chat_id": "999", "message_id": "555111"},
        metadata={"queue_id": "testqid0001"},
        platform_message_id="555111",
    )
    spool.enqueue(
        session_key="agent:main:telegram:dm:999",
        text="served task",
        source={"platform": "telegram", "chat_id": "999", "message_id": "555333"},
        metadata={"queue_id": "testqid0003"},
        platform_message_id="555333",
    )
    spool.mark_served("testqid0003", reason="unit-test")

    runner = _Runner()
    spool.restore_into_runner(runner)
    by_id = {e.metadata.get("queue_id"): e for e in runner.events}
    assert "testqid0003" not in by_id, "served item must not be restored"
    ev = by_id["testqid0001"]
    assert ev.metadata.get("queue_platform_message_id") == "555111"
