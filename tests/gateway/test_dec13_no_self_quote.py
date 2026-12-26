"""HANDOFF_PATCH_DEC13_NO_SELF_QUOTE: агент не цитирует сам себя.

Живой случай 13.12: оператор ответил на отчёт агента и написал задачу
(anchor 202311). Первый бабл нового хода из /q процитировал **отчёт** (202231),
потому что `_queued_first_reply_anchor` ставит `user_reply_to` первым, а это и
был наш собственный pmid.
"""

from types import SimpleNamespace

import pytest

from gateway import tg_anchor_audit
from gateway.run import _queued_first_reply_anchor, _queued_user_reply_to


def _event(reply_to):
    return SimpleNamespace(reply_to_message_id=reply_to)


def _source(chat_id="210540672"):
    return SimpleNamespace(chat_id=chat_id)


def test_own_message_is_not_quoted(monkeypatch):
    """Ответ на наш отчёт не должен становиться цитатой."""
    monkeypatch.setattr(tg_anchor_audit, "is_outgoing", lambda cid, mid: str(mid) == "202231")
    assert _queued_user_reply_to(_event("202231"), _source()) is None
    # и тогда побеждает anchor задачи
    assert _queued_first_reply_anchor("202311", "202311", None) == "202311"


def test_user_message_is_still_quoted(monkeypatch):
    """Ответ на сообщение пользователя сохраняет приоритет (DEC11)."""
    monkeypatch.setattr(tg_anchor_audit, "is_outgoing", lambda cid, mid: False)
    assert _queued_user_reply_to(_event("202300"), _source()) == "202300"
    assert _queued_first_reply_anchor("A", "Q", "202300") == "202300"


def test_no_reply_passes_none(monkeypatch):
    monkeypatch.setattr(tg_anchor_audit, "is_outgoing", lambda cid, mid: True)
    assert _queued_user_reply_to(_event(None), _source()) is None


def test_registry_backfill_is_picked_up(monkeypatch, tmp_path):
    """HANDOFF_PATCH_DEC13_NO_SELF_QUOTE: бэкфилл файла виден без рестарта.

    Живой провал: реестр начал наполняться только после рестарта, поэтому
    старый отчёт (202317) не был в кэше и цитата снова ушла на него.
    """
    from gateway import tg_anchor_audit as audit

    path = tmp_path / "outgoing.txt"
    monkeypatch.setattr(audit, "_OUTGOING_PATH", path)
    monkeypatch.setattr(audit, "_OUTGOING_CACHE", set())
    monkeypatch.setattr(audit, "_OUTGOING_LOADED", False)
    monkeypatch.setattr(audit, "_OUTGOING_MTIME", 0.0)

    path.write_text("", encoding="utf-8")
    assert audit.is_outgoing("210540672", "202317") is False

    # внешний бэкфилл: файл пополнился после первого чтения
    import time as _t
    _t.sleep(0.01)
    path.write_text("210540672:202317\n", encoding="utf-8")
    assert audit.is_outgoing("210540672", "202317") is True


def test_registry_roundtrip(monkeypatch, tmp_path):
    """register_outgoing → is_outgoing (файл изолирован, кэш чистый)."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(tg_anchor_audit, "_OUTGOING_PATH", tmp_path / "ids.txt")
    monkeypatch.setattr(tg_anchor_audit, "_OUTGOING_CACHE", set())
    monkeypatch.setattr(tg_anchor_audit, "_OUTGOING_LOADED", False)

    tg_anchor_audit.register_outgoing("210540672", {"message_id": 777})
    assert tg_anchor_audit.is_outgoing("210540672", "777") is True
    assert tg_anchor_audit.is_outgoing("210540672", "778") is False
    assert tg_anchor_audit.is_outgoing("999", "777") is False
