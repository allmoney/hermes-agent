"""INBOUND_WAL_DEC10 — write-ahead журнал входящих сообщений.

Дефект (09.12.2026): сообщение пришло, пока шёл другой ход; ход убило по
idle-timeout до первого ответа, и текст сохранился только превью [:80] в
gateway.log. Восстановление давало обрывок.

Решение: писать полный текст на диск ДО любой обработки. Append-only JSONL,
fsync на каждую запись. Вторая запись с тем же id и stage="served" ставится,
когда сообщение реально попало в транскрипт.

Сторож q-lost-inbound-guard читает журнал первым источником: если для
записи stage="ingress" нет "served" — сообщение потеряно, и текст полный.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

WAL_PATH = Path(os.environ.get("HERMES_INBOUND_WAL", "/root/.hermes/state/inbound-wal.jsonl"))
# Держим только хвост: файл ротируется по размеру, чтобы не рос бесконечно.
MAX_BYTES = 8 * 1024 * 1024


def _suppressed_in_tests() -> bool:
    """Не писать в боевой журнал из pytest-прогонов.

    Живой случай dec10: gateway-тесты вызывают _handle_message и засыпали
    боевой WAL тестовыми «first/second/hello group». Настоящие прогоны
    используют боевой путь, тесты — временный (HERMES_INBOUND_WAL_TEST=1).
    """
    if os.environ.get("HERMES_INBOUND_WAL_TEST") == "1":
        return False
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _rotate_if_needed() -> None:
    try:
        if WAL_PATH.exists() and WAL_PATH.stat().st_size > MAX_BYTES:
            WAL_PATH.replace(WAL_PATH.with_suffix(".1.jsonl"))
    except Exception:
        pass


def _append(record: dict) -> bool:
    try:
        _rotate_if_needed()
        WAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(WAL_PATH, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except Exception as exc:  # noqa: BLE001
        # HANDOFF_PATCH_DEC14_WAL_EARLIEST: молчаливый отказ = невидимый разрыв.
        # 14.12 WAL не писал 10.5 часов, и причину пришлось искать по mtime файла.
        try:
            import logging

            logging.getLogger(__name__).warning(
                "inbound WAL write failed (%s): %s", type(exc).__name__, exc
            )
        except Exception:
            pass
        return False


def _wid(platform: str, chat_id: str, message_id: str, text: str,
         media_urls: list | None = None) -> str:
    """Стабильный id записи WAL.

    dec28: вложения входят в id. Раньше два разных фото с пустой подписью в
    одну секунду (message_id не у всех платформ есть, text совпадает) давали
    один id, и вторая запись выглядела «уже обслуженной» первой. Текст-only
    сообщения сохраняют прежний id (суффикса нет), чтобы старые записи WAL и
    их served-пары оставались валидными.
    """
    raw = f"{platform}|{chat_id}|{message_id}|{text}"
    media = sorted(str(u) for u in (media_urls or []) if u)
    if media:
        raw += "|" + hashlib.sha256("\n".join(media).encode("utf-8")).hexdigest()[:16]
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def record_ingress(event, source) -> str | None:
    """Записать входящее сообщение ДО обработки. Возвращает id записи."""
    if _suppressed_in_tests():
        return None
    try:
        text = getattr(event, "text", None) or ""
        # dec28: вложения без подписи — полноценное сообщение. Раньше
        # `if not text.strip(): return None` выбрасывал его из WAL, и при
        # idle-timeout восстанавливать было нечего (живой случай: фото с
        # двумя картинками и пустой подписью, 09.12).
        media_urls = [str(u) for u in (getattr(event, "media_urls", None) or []) if u]
        media_types = [str(t) for t in (getattr(event, "media_types", None) or []) if t]
        if not text.strip() and not media_urls:
            return None
        # Служебные события и slash-команды — не пользовательские задачи.
        # Команды (/q, /new …) обрабатываются синхронно и сами durable
        # (спул /q), поэтому в журнал задач их не пишем: иначе сторож
        # принял бы команду за потерянную задачу.
        if getattr(event, "internal", False):
            return None
        if text.lstrip().startswith("/"):
            return None
        platform = str(getattr(getattr(source, "platform", ""), "value", "") or "")
        chat_id = str(getattr(source, "chat_id", "") or "")
        message_id = str(getattr(event, "message_id", "") or "")
        wid = _wid(platform, chat_id, message_id, text, media_urls)
        # DEC10_WAL_SERVED: id должен переживать пересборку события из очереди
        # (busy-путь кладёт event в очередь, а на выходе может быть другой
        # объект без _inbound_wal_id). metadata копируется вместе с событием.
        try:
            meta = getattr(event, "metadata", None)
            if isinstance(meta, dict):
                meta["inbound_wal_id"] = wid
        except Exception:
            pass
        ok = _append({
            "id": wid,
            "stage": "ingress",
            "ts": time.time(),
            "platform": platform,
            "chat_id": chat_id,
            "user_id": str(getattr(event, "user_id", "") or ""),
            "message_id": message_id,
            "reply_to_id": str(getattr(event, "reply_to_message_id", "") or ""),
            "text": text,
            "media_urls": media_urls,
            "media_types": media_types,
        })
        return wid if ok else None
    except Exception:
        return None


def record_served(wid: str | None) -> None:
    """Отметить, что сообщение попало в транскрипт (доставлено агенту)."""
    if not wid:
        return
    if _suppressed_in_tests():
        return
    _append({"id": wid, "stage": "served", "ts": time.time()})


def wid_for_event(event, source=None) -> str | None:
    """DEC10_WAL_SERVED: найти id записи для события на выходе хода.

    Порядок: атрибут (быстрый путь) → metadata (переживает очередь) →
    пересчёт из платформы/чата/message_id/текста (последний шанс).
    """
    wid = getattr(event, "_inbound_wal_id", None)
    if wid:
        return str(wid)
    meta = getattr(event, "metadata", None)
    if isinstance(meta, dict):
        wid = meta.get("inbound_wal_id")
        if wid:
            return str(wid)
    try:
        src = source if source is not None else getattr(event, "source", None)
        text = getattr(event, "text", None) or ""
        # dec28: медиа-без-подписи тоже имеет запись в WAL — её id считается
        # с media_urls (как в record_ingress), иначе served не найдёт ingress.
        media_urls = [str(u) for u in (getattr(event, "media_urls", None) or []) if u]
        if not text.strip() and not media_urls:
            return None
        platform = str(getattr(getattr(src, "platform", ""), "value", "") or "")
        chat_id = str(getattr(src, "chat_id", "") or "")
        message_id = str(getattr(event, "message_id", "") or "")
        if not message_id:
            return None
        return _wid(platform, chat_id, message_id, text, media_urls)
    except Exception:
        return None


def record_served_for_event(event, source=None) -> None:
    """DEC10_WAL_SERVED: отметить served по событию, а не по голому id."""
    record_served(wid_for_event(event, source))


def read_records(path: Path | None = None) -> list[dict]:
    p = Path(path or WAL_PATH)
    out: list[dict] = []
    try:
        with open(p, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return out


def lost_messages(records: list[dict], *, min_age_s: float = 120.0,
                  window_hours: float = 24.0) -> list[dict]:
    """Записи ingress без served — потерянные. Полный текст внутри."""
    served = {r.get("id") for r in records if r.get("stage") == "served"}
    cutoff = time.time() - window_hours * 3600
    now = time.time()
    out = []
    seen: set[str] = set()
    for r in records:
        if r.get("stage") != "ingress":
            continue
        rid = r.get("id")
        if rid in served or rid in seen:
            continue
        ts = float(r.get("ts") or 0)
        if ts < cutoff or (now - ts) < min_age_s:
            continue
        seen.add(rid)
        out.append(r)
    return out
