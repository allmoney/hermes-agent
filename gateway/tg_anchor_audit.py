"""TG_ANCHOR_AUDIT_DEC10 — факты о цитировании исходящих Telegram-сообщений.

Проблема: агент не может прочитать свои отправленные сообщения через Bot API,
поэтому «первый бабл без цитаты» невозможно ни подтвердить, ни опровергнуть
постфактум. Модуль пишет в JSONL что запросили и что ответил Telegram:

- ``requested`` — какой ``reply_to_message_id`` ушёл в sendMessage;
- ``applied``   — применил ли Telegram цитату (в ответе есть reply_to_message);
- ``rejected``  — Telegram ответил «message to be replied not found» (якорь
  недоступен: удалён, слишком старый, чужой чат) и адаптер отправил без reply.

Пишем только когда был запрошен якорь — обычные сообщения журнал не засоряют.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

AUDIT_PATH = Path(
    os.environ.get("HERMES_TG_ANCHOR_AUDIT", "/root/.hermes/state/tg-anchor-audit.jsonl")
)
MAX_BYTES = 2 * 1024 * 1024


def _append(rec: dict) -> None:
    try:
        if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in os.sys.modules:
            return
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        if AUDIT_PATH.exists() and AUDIT_PATH.stat().st_size > MAX_BYTES:
            AUDIT_PATH.replace(AUDIT_PATH.with_suffix(".1"))
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        pass


def audit_applied(chat_id, requested, msg) -> None:
    """Записать результат успешного sendMessage, если якорь запрашивался."""
    if not requested:
        return
    try:
        # TG_ANCHOR_AUDIT_RICH_DEC10: rich sends return a raw Bot API dict
        # (sendRichMessage), legacy sends a PTB Message object. Support both.
        if isinstance(msg, dict):
            applied = msg.get("reply_to_message") is not None
        else:
            applied = getattr(msg, "reply_to_message", None) is not None
    except Exception:
        applied = None
    try:
        if isinstance(msg, dict):
            message_id = msg.get("message_id", "")
        else:
            message_id = getattr(msg, "message_id", "")
    except Exception:
        message_id = ""
    _append({
        "ts": time.time(),
        "kind": "applied" if applied else "ignored",
        "chat_id": str(chat_id),
        "requested": str(requested),
        "message_id": str(message_id or ""),
        "applied": applied,
    })


def audit_rejected(chat_id, requested, error) -> None:
    """Telegram отверг якорь — сообщение уйдёт без цитаты."""
    if not requested:
        return
    _append({
        "ts": time.time(),
        "kind": "rejected",
        "chat_id": str(chat_id),
        "requested": str(requested),
        "error": str(error)[:300],
    })


def audit_request(chat_id, requested, origin: str) -> None:
    """Записать намерение доставить с цитатой (для rich-пути и отладки)."""
    if not requested:
        return
    _append({
        "ts": time.time(),
        "kind": "request",
        "chat_id": str(chat_id),
        "requested": str(requested),
        "origin": origin,
    })


# HANDOFF_PATCH_DEC13_NO_SELF_QUOTE: реестр СВОИХ отправленных сообщений.
# 13.12 оператор ответил на отчёт агента и написал задачу — первый бабл нового
# хода из /q процитировал этот отчёт, то есть агент процитировал сам себя:
# `_queued_first_reply_anchor(..., user_reply_to=202231)` вернул 202231, хотя
# anchor задачи был 202311. Отличить «пользователь ответил на своё» от
# «пользователь ответил на моё» можно только по реестру исходящих id.
_OUTGOING_PATH = Path(
    os.environ.get("HERMES_TG_OUTGOING", "/root/.hermes/state/tg-outgoing-ids.txt")
)
_OUTGOING_CACHE: set[str] = set()
_OUTGOING_LOADED = False
_OUTGOING_MAX = 2000
_OUTGOING_MTIME = 0.0


def register_outgoing(chat_id, msg) -> None:
    """Запомнить message_id своего сообщения (вызывается после успешной отправки)."""
    global _OUTGOING_LOADED
    try:
        if isinstance(msg, dict):
            message_id = msg.get("message_id", "")
        else:
            message_id = getattr(msg, "message_id", "")
        if not message_id:
            return
        key = f"{chat_id}:{message_id}"
        _OUTGOING_CACHE.add(key)
        if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in os.sys.modules:
            return
        _OUTGOING_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _OUTGOING_PATH.open("a", encoding="utf-8") as fh:
            fh.write(key + "\n")
        _OUTGOING_LOADED = True
    except Exception:
        pass


def is_outgoing(chat_id, message_id) -> bool:
    """True, если это сообщение отправили мы сами (цитировать его нельзя)."""
    global _OUTGOING_LOADED, _OUTGOING_MTIME
    if not message_id:
        return False
    key = f"{chat_id}:{message_id}"
    if key in _OUTGOING_CACHE:
        return True
    # HANDOFF_PATCH_DEC13_NO_SELF_QUOTE: файл реестра может пополниться
    # извне (бэкфилл истории). Перечитываем по mtime, иначе кэш, собранный
    # при первом вызове на пустом файле, навсегда остаётся пустым.
    try:
        mtime = _OUTGOING_PATH.stat().st_mtime if _OUTGOING_PATH.exists() else 0.0
        if _OUTGOING_LOADED and mtime <= _OUTGOING_MTIME:
            return False
        _OUTGOING_MTIME = mtime
    except Exception:
        pass
    try:
        if not _OUTGOING_PATH.exists():
            _OUTGOING_LOADED = True
            return False
        lines = _OUTGOING_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-_OUTGOING_MAX:]:
            if line.strip():
                _OUTGOING_CACHE.add(line.strip())
        _OUTGOING_LOADED = True
    except Exception:
        _OUTGOING_LOADED = True
    return key in _OUTGOING_CACHE
