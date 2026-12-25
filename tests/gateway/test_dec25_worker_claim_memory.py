"""DEC25_WORKER_CLAIM_RESPECT (memory path).

Гейтвей держит очередь в памяти (pending_slot / queued_events) и достаёт
события оттуда мимо файла. is_claimed_by_worker закрывает эту дыру: элемент,
захваченный q-worker.py, не должен выполняться ещё и ходом шлюза.
"""
from __future__ import annotations

import json
import time

import pytest

from gateway import queued_prompt_spool as spool


@pytest.fixture()
def spool_file(tmp_path, monkeypatch):
    path = tmp_path / "queued_prompts.json"
    monkeypatch.setattr(spool, "_path", lambda: path)
    return path


def _item(qid: str, claimed_by=None, claimed_at=None) -> dict:
    meta = {}
    if claimed_by:
        meta["claimed_by"] = claimed_by
        meta["claimed_at"] = claimed_at if claimed_at is not None else time.time()
    return {
        "id": qid,
        "text": f"task {qid}",
        "served_at": None,
        "source": {},
        "metadata": meta,
    }


def test_unclaimed_item_is_not_claimed(spool_file):
    spool_file.write_text(json.dumps([_item("aaa")]), encoding="utf-8")
    assert spool.is_claimed_by_worker("aaa") is False


def test_fresh_claim_is_respected(spool_file):
    spool_file.write_text(
        json.dumps([_item("bbb", "w1", time.time() - 60)]), encoding="utf-8"
    )
    assert spool.is_claimed_by_worker("bbb") is True


def test_stale_claim_expires(spool_file):
    """Упавший воркер не блокирует запись навсегда."""
    spool_file.write_text(
        json.dumps([_item("ccc", "w2", time.time() - 7300)]), encoding="utf-8"
    )
    assert spool.is_claimed_by_worker("ccc") is False


def test_unknown_id_and_empty_id(spool_file):
    spool_file.write_text(json.dumps([_item("ddd", "w1")]), encoding="utf-8")
    assert spool.is_claimed_by_worker("nope") is False
    assert spool.is_claimed_by_worker("") is False


def test_broken_claimed_at_is_not_alive(spool_file):
    spool_file.write_text(
        json.dumps([_item("eee", "w1", "not-a-number")]), encoding="utf-8"
    )
    assert spool.is_claimed_by_worker("eee") is False


def test_promote_skips_claimed_head(spool_file, monkeypatch):
    """_promote_queued_event снимает с головы захваченное и берёт следующее."""
    import gateway.run as run_mod

    spool_file.write_text(
        json.dumps([_item("head", "w1"), _item("second")]), encoding="utf-8"
    )

    class _Ev:
        def __init__(self, qid):
            self.metadata = {"queue_id": qid}

    class _Conv:
        queued_events = [_Ev("head"), _Ev("second")]

    class _State:
        conversation = _Conv()

    class _Self:
        _peek_session_state = staticmethod(lambda _sk: _State())

    out = run_mod.GatewayRunner._promote_queued_event(_Self(), "sk", None, None)
    assert out is not None
    assert out.metadata["queue_id"] == "second"
    assert _Conv.queued_events == []
