"""Durable FIFO spool for Telegram/gateway ``/queue`` prompts.

The live gateway keeps queued MessageEvents in memory.  This small ledger makes
those events survive a graceful restart: enqueue publishes before the event is
made runnable, and dequeue acknowledges only after the event is removed from
the adapter slot.  Files are profile-local via get_hermes_home().

aug28 durability fix (queue task #7, /reset + /new):
  - ``clear_session`` was called from ``_clear_conversation_scope`` on every
    conversation boundary (``/new``, ``/reset``, idle-expiry, compression-
    exhausted auto-reset).  That destroyed the durable ledger at exactly the
    moment the user started a fresh session, so any item that had not yet been
    acked was permanently lost the instant the user typed ``/reset``.
    The ledger is now boundary-proof: items only leave it on explicit
    completion (``queue_completed`` / ``ack``) or on an explicit clear.
  - ``ack`` was called at dequeue time (the moment the event was popped from
    the adapter's slot).  If the gateway crashed, was OOM-killed, or the run
    was interrupted between dequeue and completion, the item had already been
    removed from the spool and could not be recovered.  ``_dequeue_pending_
    event`` no longer acks; the drain calls ``queue_completed`` after each
    queued item's turn has been delivered to the agent.
  - ``restore_into_runner`` could re-inject an item that was still in flight
    in a live session (e.g. after ``/reset`` mid-run, when the spool still
    holds the in-flight item because completion had not happened yet).  A
    process-local ``_started`` set makes restore idempotent: an item whose
    ``queue_id`` was already injected into a live adapter during this process
    is skipped rather than duplicated.
"""
from __future__ import annotations

# HANDOFF_PATCH_SEP11_QUEUE_ACK_AUDIT
# HANDOFF_PATCH_SEP11_QUEUE_REPLY_ANCHOR
import json
import inspect
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_LOG = logging.getLogger(__name__)


def _answer_probe(db, session_id, platform_message_id):
    """DEC11_ASYNC_PROBE_UNWRAP: ответ есть только при реальном assistant-row.

    ``runner._session_db`` — это ``AsyncSessionDB``: любой атрибут через
    ``__getattr__`` превращается в ``async def _offloaded``. Синхронный вызов
    такой обёртки возвращает КОРУТИНУ, а ``bool(coroutine)`` — всегда True,
    поэтому settle помечал всю очередь как отвеченную (dec11 06:31: 13 из 13).
    Разворачиваем прокси до синхронного SessionDB и никогда не считаем hit,
    если вернулся awaitable.
    """
    if db is None or not session_id or not platform_message_id:
        return False, None
    owner = db
    raw = getattr(db, "_db", None)
    if raw is not None and callable(
        getattr(raw, "has_answer_for_platform_message_id", None)
    ):
        owner = raw
    fn = getattr(owner, "has_answer_for_platform_message_id", None)
    if not callable(fn):
        return False, None
    name = getattr(fn, "__name__", None)
    try:
        value = fn(str(session_id), str(platform_message_id))
    except Exception:
        return False, name
    if inspect.isawaitable(value):
        try:
            value.close()
        except Exception:
            pass
        return False, name
    return bool(value), name
# Process-local: set of queue_ids that have already been injected into a live
# adapter during THIS gateway process.  Cleared on restart, so a crashed run
# is re-injected on the next startup (at-least-once delivery).  The set only
# guards against same-process double-injection (e.g. after a /reset that
# clears live state but not the spool while the current item is mid-run).
_started: set[str] = set()
# DEC25_DISPATCH_MARK: queue_ids, которые ход РЕАЛЬНО взял в работу в этом
# процессе. Отдельно от ``_started``: там же лежат элементы, восстановленные
# при рестарте (идемпотентность restore), а они не «в работе», а «ждут хода».
# Гейт сверки DEC24_RECONCILE_SKIP_INFLIGHT обязан смотреть именно сюда,
# иначе после рестарта он отключает сверку целиком (25.12: 121 элемент).
_in_flight: set[str] = set()


def _path() -> Path:
    from hermes_constants import get_hermes_home
    p = get_hermes_home() / "queued_prompts.json"
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    return p


def _audit_path() -> Path:
    return _path().with_name("queued_prompts.audit.jsonl")


def _audit(event: str, item_id: str | None = None, **fields: Any) -> None:
    """Append lifecycle evidence without copying queued message content.

    DEC22_AUDIT_APPEND: раньше каждое событие читало ВЕСЬ файл аудита
    (21.12 — 5.3 МБ / 31 140 строк), дописывало строку и делало
    mkstemp+write+fsync+os.replace. На carry-over это O(n^2) по объёму:
    643 события подряд = гигабайты записи внутри event loop. 21.12 в
    11:01:36 gateway.shutdown_watchdog зафиксировал «missed 3 consecutive
    liveness probes» и вышел с кодом 75 ровно между take_session() и
    requeue_items() — 64 задачи /q остались carried_over без carried_back.
    Теперь O(1): O_WRONLY|O_CREAT|O_APPEND, одна строка JSON, fsync.
    Частичная последняя строка после падения процесса — норма для jsonl
    (читатели пропускают нераспарсенные строки), зато нет перезаписи
    файла и нет чтения prior в память.
    """
    record: dict[str, Any] = {
        "ts": time.time(),
        "event": event,
    }
    if item_id:
        record["id"] = str(item_id)
    record.update(fields)
    path = _audit_path()
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with _LOCK:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        # Audit evidence is best-effort: a disk problem must never break the
        # queue surface itself (enqueue/ack/clear), only its observability.
        _LOG.warning("queue audit write failed (%s): %s", event, exc)


def _read() -> list[dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def is_claimed_by_worker(queue_id: str, ttl: float = 7200.0) -> bool:
    """DEC25_WORKER_CLAIM_RESPECT (memory path): взят ли элемент воркером.

    restore_into_runner фильтрует захваченные записи при восстановлении из
    файла, но живой гейтвей держит уже загруженные события в памяти
    (pending_slot / queued_events) и достаёт их оттуда мимо файла. Без этой
    проверки гейтвей и q-worker.py выполняют одну задачу дважды. Захват
    протухает по ttl, поэтому упавший воркер не блокирует запись навсегда.
    """
    if not queue_id:
        return False
    for item in _read():
        if str(item.get("id") or "") != str(queue_id):
            continue
        meta = item.get("metadata") or {}
        if not meta.get("claimed_by"):
            return False
        try:
            return (time.time() - float(meta.get("claimed_at") or 0)) <= ttl
        except (TypeError, ValueError):
            return False
    return False


def _write(items: list[dict[str, Any]]) -> None:
    path = _path()
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def mark_dispatched(item_id: str | None) -> bool:
    """DEC25_DISPATCH_MARK: «элемент реально взят в работу ходом».

    Живой дефект 25.12: ``mark_started`` вызывался ТОЛЬКО из
    ``restore_into_runner`` и carryover-replay, то есть метку «начата»
    получал каждый элемент, восстановленный при рестарте (02:11:12 —
    121 запись разом), а реальное взятие в работу не отмечалось никогда.
    Панель рисовала 121 🔒 из 123 незавершённых, и бейдж переставал
    отражать работу.

    Теперь два разных факта: ``metadata.restored_at`` — «поднят из спула»,
    ``metadata.queue_started_at`` — «ход действительно начал этот элемент».
    """
    if not item_id:
        return False
    with _LOCK:
        items = _read()
        for item in items:
            if str(item.get("id")) != str(item_id):
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                item["metadata"] = metadata
            if metadata.get("queue_started_at"):
                return False
            metadata["queue_started_at"] = time.time()
            _write(items)
            _in_flight.add(str(item_id))
            _audit("dispatched", str(item_id))
            return True
    return False


def mark_restored(item_id: str | None) -> bool:
    """DEC25_DISPATCH_MARK: «элемент поднят из спула после рестарта».

    Отдельная метка, чтобы «восстановлен» не читался панелью как «в работе».
    """
    if not item_id:
        return False
    with _LOCK:
        items = _read()
        for item in items:
            if str(item.get("id")) != str(item_id):
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                item["metadata"] = metadata
            if metadata.get("restored_at"):
                return False
            metadata["restored_at"] = time.time()
            _write(items)
            return True
    return False


def mark_started(item_id: str | None) -> bool:
    """DEC12_QUEUE_STARTED: durable-отметка «элемент взят в работу».
    Панель /q рисует три состояния: ожидает → 🔒 начата → ✓ отдана, причём
    «начата» берётся из ``metadata.queue_started_at``. После перехода на
    process-local ``_started``-set (нужен для идемпотентного restore) это поле
    перестало писаться, и среднее состояние умерло: у всех 425 записей в
    metadata были только queue_reply_anchor / requeued_at / requeue_count.

    Пишем отметку в тот же durable ledger, под тем же ``_LOCK``, что и
    ``_started``: рестарт не теряет факт «в работе». Идемпотентно — повторный
    вызов не двигает timestamp.
    """
    if not item_id:
        return False
    with _LOCK:
        items = _read()
        for item in items:
            if str(item.get("id")) != str(item_id):
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                item["metadata"] = metadata
            if metadata.get("queue_started_at"):
                return False
            metadata["queue_started_at"] = time.time()
            _write(items)
            _audit("started", str(item_id))
            return True
    return False


def clear_started(item_id: str | None, *, reason: str = "") -> bool:
    """DEC13_QUEUE_RETRY_RESET: снять durable-метку «начата» после провала.

    Живой дефект 13.12: ход, поднятый из /q, падал на 502 пула
    («All keys exhausted»), результат приходил с failed=True, ack не ставился —
    и ``metadata.queue_started_at`` оставался навсегда. Панель /q показывала
    «🔒 начата» у десятков записей, хотя ни одна не выполнялась. Метка должна
    означать «в работе СЕЙЧАС», а не «когда-то пытались»: при провале/аборте
    снимаем её и фиксируем попытку, элемент возвращается в «ожидает» и будет
    взят следующим проходом очереди.
    """
    if not item_id:
        return False
    changed = False
    with _LOCK:
        items = _read()
        for item in items:
            if not isinstance(item, dict) or str(item.get("id")) != str(item_id):
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                item["metadata"] = metadata
            if not metadata.get("queue_started_at"):
                return False
            metadata.pop("queue_started_at", None)
            _in_flight.discard(str(item_id))
            try:
                metadata["requeue_count"] = int(metadata.get("requeue_count") or 0) + 1
            except Exception:
                metadata["requeue_count"] = 1
            metadata["last_retry_at"] = time.time()
            if reason:
                metadata["last_retry_reason"] = str(reason)[:200]
            changed = True
            break
        if changed:
            _write(items)
    if changed:
        _audit(
            "requeued_after_failure",
            str(item_id),
            reason=str(reason or "turn_failed")[:200],
        )
    return changed


def enqueue(*, session_key: str, text: str, source: dict[str, Any],
            metadata: dict[str, Any] | None = None,
            platform_message_id: str | None = None,
            media_urls: list[str] | None = None,
            media_types: list[str] | None = None) -> str:
    """Persist one queue item and return its stable id.

    ``platform_message_id`` (OCT14_PMID_DEDUP) is the inbound platform
    (e.g. Telegram) message id for this task. It is stored as a TOP-LEVEL
    durable field — deliberately outside ``source`` and ``metadata`` — so
    ``SessionSource.from_dict`` and every metadata consumer stay untouched.
    ``restore_into_runner`` copies it into the live event metadata as
    ``queue_platform_message_id``, which run.py then stamps onto the
    persisted transcript row so ``has_platform_message_id()`` can dedupe
    repeat injections by id instead of by text.
    """
    with _LOCK:
        item_id = str((metadata or {}).get("queue_id") or uuid.uuid4().hex)
        items = _read()
        if not any(str(x.get("id")) == item_id for x in items):
            # Test doubles and some platform metadata may contain non-JSON
            # objects. Persist their stable string form rather than allowing a
            # best-effort durability feature to break the live FIFO queue.
            safe_source = json.loads(json.dumps(source, default=str))
            safe_metadata = json.loads(json.dumps(metadata or {}, default=str))
            # Bind every durable Telegram task to its own source message at
            # enqueue time.  Session-level delivery state is not an anchor and
            # may belong to a neighbouring FIFO item.
            # DEC11_QUEUE_ANCHOR_PMID_PRIORITY: the per-task inbound id
            # (platform_message_id) beats source.message_id. The latter is
            # session-level delivery state and may already belong to a NEWER
            # FIFO item — that shift made the answer quote a neighbouring
            # task's message instead of the one being answered.
            if (
                isinstance(safe_metadata, dict)
                and isinstance(safe_source, dict)
                and safe_metadata.get("queue_reply_anchor") is None
                and str(safe_source.get("platform") or "").lower() == "telegram"
            ):
                _anchor_pmid = platform_message_id or safe_source.get("message_id")
                if _anchor_pmid is not None:
                    safe_metadata["queue_reply_anchor"] = str(_anchor_pmid)
            # DEC12_QUEUE_ID_AT_ENQUEUE: drain-side settle in run.py keys off
            # ``event.metadata["queue_id"]``, but only restore_into_runner used to
            # set it.  A LIVE item therefore never got acked after a successful
            # turn and stayed unserved until someone asked for the queue depth —
            # which re-delivered it on the next turn (the same answer went out 4×
            # and each copy quoted a neighbouring task).  Stamp it here so the
            # existing ack contract covers live items too.
            if isinstance(safe_metadata, dict) and not safe_metadata.get("queue_id"):
                safe_metadata["queue_id"] = item_id
            _pmid = platform_message_id
            if _pmid is None and isinstance(safe_metadata, dict):
                _pmid = safe_metadata.get("queue_platform_message_id")
            if _pmid is None and isinstance(safe_source, dict):
                _pmid = safe_source.get("message_id")
            # HANDOFF_PATCH_NOV17_RECONCILE_DELIVERED: без created_at у элемента
            # нет возраста, и сверка с транскриптом не может отличить свежий
            # pending от давно отвеченного.
            item = {"id": item_id, "session_key": session_key,
                    "text": text, "source": safe_source,
                    "metadata": safe_metadata,
                    "created_at": time.time()}
            # dec28: вложения переживают очередь/рестарт. Раньше /q хранил
            # только текст: фото без подписи восстановить было нельзя.
            _m_urls = [str(u) for u in (media_urls or []) if u]
            _m_types = [str(t) for t in (media_types or []) if t]
            if _m_urls:
                item["media_urls"] = _m_urls
            if _m_types:
                item["media_types"] = _m_types
            if _pmid is not None:
                item["platform_message_id"] = str(_pmid)
            items.append(item)
            _write(items)
            _audit("enqueued", item_id, session_key=session_key)
        return item_id


def ack(item_id: str | None) -> None:
    if not item_id:
        return
    with _LOCK:
        items = [x for x in _read() if str(x.get("id")) != str(item_id)]
        _write(items)
        _audit("acknowledged", item_id)


# HANDOFF_PATCH_SEP11_RESULT_CONTRACT: narrow queue-ack success predicate
# DEC30_PROVIDER_STUB_MARKERS: санитизированные ответы об ошибке провайдера
# (см. gateway/run.py:_gateway_provider_error_reply, dec13) начинаются
# «⚠️ Провайдер не отдал ответ…» / «⚠️ Модель вернула нечитаемый ответ…».
# Ни одного из этих префиксов не было ни в этом регексе, ни в
# _STUB_ANSWER_MARKERS: ход с 502 «No enabled LLM keys pass admission
# thresholds» считался УСПЕШНЫМ ответом (живой замер 30.12: 3 записи /q
# закрыты после такого хода).
_PROVIDER_ERROR_FINAL_RE = re.compile(
    r"^\s*(?:⚠️\s*)?(?:provider\s+error|provider\s+authentication\s+failed|"
    r"the\s+model\s+provider\s+is\s+rate-limiting|the\s+model\s+server\s+is\s+not\s+responding|"
    r"the\s+model\s+provider\s+rejected\s+the\s+request|provider\s+rate\s+limit|"
    r"провайдер\s+не\s+отдал\s+ответ|"
    r"модель\s+вернула\s+нечитаемый\s+ответ)\b",
    re.IGNORECASE,
)


def queued_turn_should_retry(result: Any) -> bool:
    """Whether a queued result is a sanitized transient provider failure."""
    if not isinstance(result, dict):
        return False
    return bool(_PROVIDER_ERROR_FINAL_RE.match(str(result.get("final_response") or "").strip()))


def queued_turn_succeeded(result: Any) -> bool:
    """Return true only when a queued turn produced a real final result.

    ``completed=True`` is not sufficient: finalization can produce synthetic
    fallback text after provider failures, exhaustion, interruption, or
    compaction.  The normal text-response exit is the narrow success contract
    for durable queue acknowledgement. Gateway-sanitized provider error text
    must also remain pending even when it carries a text-response exit reason.

    DEC25_UNDELIVERED_NOT_DELIVERED: a produced answer that never reached the
    platform (Telegram timeout) is not a delivery either — the ``queue_id``
    key is set by the gateway when the first-response send fails twice.
    """
    if not isinstance(result, dict):
        return False
    if result.get("queued_first_undelivered"):
        return False
    reason = str(result.get("turn_exit_reason") or "")
    final_response = result.get("final_response")
    response_text = str(final_response or "").strip()
    return (
        result.get("completed") is True
        and not result.get("failed")
        and result.get("interrupted") is not True
        and result.get("partial") is not True
        and bool(response_text)
        and not queued_turn_should_retry(result)
        and reason.startswith("text_response(")
    )


def _archive_dir() -> Path:
    # HANDOFF_PATCH_SEP14_QUEUE_BOUNDARY_SNAPSHOT: recovery snapshots live next
    # to the ledger so any accidental boundary removal can be undone by hand.
    return _path().with_name(_path().name + ".cleared")


def _archive_items(session_key: str, items: list[dict[str, Any]], *, reason: str) -> str | None:
    """Persist a recovery snapshot of ``items`` and return its path."""
    if not items:
        return None
    try:
        d = _archive_dir()
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        name = f"{stamp}-{uuid.uuid4().hex[:8]}.json"
        payload = {
            "archived_at": time.time(),
            "reason": reason,
            "session_key": session_key,
            "items": items,
        }
        final = d / name
        tmp = d / f".{name}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
        _audit("archived", None, session_key=session_key, reason=reason,
               count=len(items), snapshot=str(final))
        return str(final)
    except OSError as exc:
        _LOG.warning("queue archive write failed (%s): %s", reason, exc)
        _audit("archive_failed", None, session_key=session_key, reason=reason,
               count=len(items))
        return None


def clear_session(session_key: str) -> None:
    """Remove queued work only when a real conversation boundary is requested.

    HANDOFF_PATCH_SEP14_QUEUE_BOUNDARY_SNAPSHOT: the removal is recoverable —
    items are archived before they leave the ledger, so even a boundary that
    intentionally drops work (/resume to another session, expiry finalization)
    can never silently lose a task.
    """
    if not session_key:
        return
    with _LOCK:
        current = _read()
        removed = [x for x in current if x.get("session_key") == session_key]
        if not removed:
            return
        _archive_items(session_key, removed, reason="clear_session")
        items = [x for x in current if x.get("session_key") != session_key]
        _write(items)
        for item in removed:
            _audit("cleared", str(item.get("id")), session_key=session_key)



# --- HANDOFF_PATCH_SEP15_SERVED_LEDGER -------------------------------------
# The durable ledger is the fail-safe ("a queued task is never lost"), but it
# is NOT the answer to "how many queued tasks are still undone?".
#
# Before this patch an item left the ledger only when its own turn ended with a
# clean ``text_response(`` exit.  Turns that delivered a real answer under an
# anomalous exit (``max_iterations_reached(90/90)``, ``partial_stream_recovery``)
# or that were consumed while the session was already busy kept the item
# forever, so the user-facing "(N queued)" counted tasks whose answers the user
# had already received.  ``mark_served`` records the delivery without deleting
# anything: the entry stays as evidence and audit trail, but stops counting as
# pending work and is never injected into a turn again.
def mark_served(
    item_id: str | None,
    *,
    reason: str = "",
    exit_reason: str = "",
    session_id: str = "",
) -> bool:
    """Mark a durable queued item as delivered without removing it."""
    if not item_id:
        return False
    changed = False
    with _LOCK:
        items = _read()
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("id")) != str(item_id):
                continue
            if item.get("served_at"):
                return False
            item["served_at"] = time.time()
            item["served_reason"] = str(reason or "delivered")
            if exit_reason:
                item["served_exit_reason"] = str(exit_reason)
            if session_id:
                item["served_session_id"] = str(session_id)
            # dec28: помеченный served больше не «в работе» — снимаем durable
            # метку старта. Иначе у закрытых записей остаётся queue_started_at,
            # и панель рисует 🔒 у уже отданных задач (живой замер: 8 таких).
            _md = item.get("metadata")
            if isinstance(_md, dict):
                _md.pop("queue_started_at", None)
            _in_flight.discard(str(item_id))
            changed = True
            break
        if changed:
            _write(items)
    if changed:
        _audit(
            "served",
            str(item_id),
            reason=str(reason or "delivered"),
            exit_reason=str(exit_reason or ""),
            session_id=str(session_id or ""),
        )
    return changed


def reopen(item_id: str | None, *, reason: str = "") -> bool:
    """DEC13_REOPEN_FALSE_MARK: снять ошибочную отметку ``served_at``.

    Нужен, когда ack/reconcile закрыл запись по off-topic или повторённому
    ответу. Возвращает элемент в pending, сохраняя историю причин в metadata.
    """
    if not item_id:
        return False
    changed = False
    with _LOCK:
        items = _read()
        for item in items:
            if not isinstance(item, dict) or str(item.get("id")) != str(item_id):
                continue
            if not item.get("served_at"):
                return False
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
                item["metadata"] = metadata
            metadata["reopened_at"] = time.time()
            metadata["reopen_reason"] = str(reason or "false_mark")[:200]
            metadata["previous_served_reason"] = str(item.get("served_reason") or "")
            item.pop("served_at", None)
            item.pop("served_reason", None)
            item.pop("served_exit_reason", None)
            changed = True
            break
        if changed:
            _write(items)
    if changed:
        _audit("reopened", str(item_id), reason=str(reason or "false_mark")[:200])
    return changed


# HANDOFF_PATCH_NOV17_RECONCILE_DELIVERED
# Счётчик «(N still to answer)» читается из durable spool и считает всё, у чего
# нет served_at. Элемент, чей ответ уже ушёл в транскрипт, оставался там
# навсегда: enqueue ставил запись, а settle-ветка срабатывала только на пути
# «dequeued top-level turn» — сообщение, доставленное как обычный ход, из
# spool не забиралось. Живой замер nov17: 17 таких записей в одной DM при 105
# корректно закрытых.
#
# Сверка идёт по ТРАНСКРИПТУ, а не по счётчикам: ищем user-строку с текстом
# элемента (в БД он хранится с префиксом "[Replying to: ...]"), затем строку
# assistant после неё в той же сессии. Оба запроса идут по PK (range scan), не
# полным сканом 3-миллионной таблицы.
_LAST_RECONCILE: float = 0.0
RECONCILE_THROTTLE_S: float = 30.0
RECONCILE_MIN_AGE_S: float = 45.0
RECONCILE_WINDOW_ROWS: int = 30000


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# HANDOFF_PATCH_NOV26_RECONCILE_GUARDS (helpers).
# Заглушки хода имеют finish_reason='stop' и раньше считались ответом: 26.11 так
# закрылись задачи, где модель просто не ответила («Operation interrupted…»).
_STUB_ANSWER_MARKERS = (
    "Operation interrupted",
    "Agent inactive for",
    "Agent idle for",
    "API call failed",
    "Streaming failed before delivery",
    "no ackable result",
    "Error code: 429",
    "Error code: 502",
    "Error code: 503",
    # DEC30_PROVIDER_STUB_MARKERS: санитизированные формы ответа об ошибке
    # провайдера (gateway.run:_gateway_provider_error_reply) и «нечитаемый»
    # ответ фильтра degenerate-output. До них в списке были только сырые
    # англ. формы — русский санитайзер их не содержал.
    "Провайдер не отдал ответ",
    "Модель вернула нечитаемый ответ",
    "No enabled LLM keys",
    "All keys exhausted",
    "Provider rate limit",
    "Provider authentication failed",
    "The model provider is rate-limiting",
    "The model provider rejected the request",
    "The model server is not responding",
)

_RECONCILE_STOPWORDS = frozenset({
    "делай", "делать", "сделай", "сделано", "всё", "все", "если", "это", "чтобы",
    "который", "почему", "разве", "задачу", "задача", "тебе", "меня", "мне", "надо",
    "нужно", "проверь", "посмотри", "разберись", "починить", "почини", "переоткрой",
    "закрыл", "аналогично", "или", "что", "как", "уже", "есть", "был", "была",
    "было", "только", "ещё", "еще", "можешь", "можно", "про", "для", "без", "при",
    "чем", "так", "него", "тоже", "этот", "эта", "эти", "пункт", "пункты",
    # DEC28: глаголы-приказы («доделай», «продолжай», «коммить») — тоже не
    # тема задачи. Живой случай: «ты задачу если не доделал - доделай» давал
    # specific={'доделал','доделай'} → overlap-гейт отказывал вечно
    # (38 записей reconcile_skipped:off_topic_answer на этом id).
    "доделай", "доделать", "доделал", "доделано", "дожми", "дожимай",
    "продолжай", "продолжи", "продолжить", "осталось", "остальное",
    "актуально", "ставь", "поправь", "коммить", "плиз",
})

# DEC13_TOPICAL_GENERIC: слова, которые есть почти в любом ответе про LLM-пул.
# Из-за них один и тот же 4012-символьный блок «кто дал мусор» проходил
# _topical_overlap для ПЯТИ разных задач (модель/ключ/пул/очередь/чат) и закрыл
# их всех. Общий токен из этого набора не доказывает, что ответ про ЭТУ задачу.
_RECONCILE_GENERIC_TOKENS = frozenset({
    "модель", "модели", "моделью", "моделей", "ключ", "ключа", "ключей", "ключи",
    "пул", "пула", "пуле", "пулом", "очередь", "очереди", "очередью", "задач",
    "задачи", "задачу", "ответ", "ответа", "ответы", "ошибка", "ошибки", "ошибку",
    "чат", "чата", "чате", "телегу", "телега", "телеге", "пропала", "пропал",
    "проверь", "сделай", "почему", "который", "такое", "приходит", "пришло",
})


# DEC30_STUB_SHAPE (jan01): заглушка — это ФОРМА, а не «слова где-то в
# тексте».  Подстрочный поиск по первым 300 символам ловил содержательный
# отчёт, который цитирует «⚠️ Провайдер не отдал ответ…» как часть разбора
# (живой пример — отчёт 30.12 «Проверил три подозрительных закрытия»), и такой
# ответ никогда не засчитывался.  Санитизированные ответы шлюза ВСЕГДА
# начинаются с маркера (после опционального ⚠️/пробелов/разметки) — проверяем
# префикс, а не вхождение.
_STUB_LEAD_CHARS = " \t\r\n*_#>•·-—⚠️❗"


def _is_stub_answer(text: str) -> bool:
    """True для служебных заглушек, которые нельзя считать ответом на задачу."""
    head = (text or "").lstrip(_STUB_LEAD_CHARS)[:300].lower()
    return any(head.startswith(marker.lower()) for marker in _STUB_ANSWER_MARKERS)


# DEC24_PROGRESSIVE_REPLY: «ответ есть» ≠ «задача закрыта».
# Живой случай 24.12: элемент 327ec2e25781 («проверь, llm-pool-autoscale-ingest
# корректно работает?») был закрыт по ответу «Смотрю, какие ещё свёрнутые блоки
# в дашборде рендерят содержимое сразу.» — это промежуточная реплика хода,
# который ушёл на другую тему. Гейт: реплика, начинающаяся с «смотрю/проверяю/
# сейчас посмотрю», — НЕ финальный ответ, вне зависимости от overlap.
_PROGRESSIVE_REPLY_MARKERS = (
    "смотрю", "сейчас смотрю", "проверяю", "сейчас проверю", "изучаю",
    "разбираюсь", "начинаю с", "продолжаю", "копаю", "запустил замер",
    "гоняю", "секунду", "минуту", "принято", "понял вопрос",
)


def _is_progressive_reply(text: str) -> bool:
    """Реплика-начало работы, а не финальный ответ.

    Проверяем НАЧАЛО текста (первые 300 символов), поэтому маркеры без
    хвостового пробела: живая реплика была «Смотрю, какие ещё…» — с запятой.
    """
    head = (text or "").lower().lstrip()[:300]
    return any(head.startswith(m) for m in _PROGRESSIVE_REPLY_MARKERS)


def _reconcile_tokens(text: str) -> set[str]:
    import re as _re

    cleaned = _re.sub(r"\[Replying to:.*?\]", " ", text or "", flags=_re.S)
    tokens: set[str] = set()
    for url in _re.findall(r"https?://[^\s]+", cleaned):
        host = _re.sub(r"^https?://", "", url).split("/")[0].lower()
        if host:
            tokens.add(host)
        path = _re.sub(r"^https?://[^/]+/?", "", url)
        for seg in path.split("/"):
            seg = seg.strip().lower()
            if len(seg) >= 4:
                tokens.add(seg)
    for word in _re.findall(r"[A-Za-zА-Яа-яЁё0-9_-]{4,}", cleaned):
        low = word.lower()
        if low not in _RECONCILE_STOPWORDS:
            tokens.add(low)
    return {t for t in tokens if len(t) >= 4}


def _topical_overlap(prompt: str, answer: str) -> bool:
    """Есть ли у ответа общий ОТЛИЧИТЕЛЬНЫЙ токен с задачей.

    DEC13_TOPICAL_GENERIC: generic-токены (модель/ключ/пул/очередь/чат) не
    считаются доказательством. Один и тот же ответ про «кто дал мусор»
    содержал их все и ошибочно закрывал пять разных задач.
    """
    want = _reconcile_tokens(prompt)
    if not want:
        return True
    got = (answer or "").lower()
    hits = [t for t in want if t in got]
    if not hits:
        return False
    specific = [t for t in hits if t not in _RECONCILE_GENERIC_TOKENS]
    if not specific:
        return False
    if len(want) <= 3:
        return True
    return len(hits) >= 2


def _topical_gate_vacuous(prompt: str) -> bool:
    """True, когда overlap ничего не доказывает: отличительных токенов ≤ 1.

    DEC28_SHORT_PROMPT_TOPICAL: «Чини», «доделай», «коммить», «делай а+б» дают
    один отличительный токен (или ноль). Требовать его в ответе — значит
    гарантированно отказывать: живой замер 28.12 — 23 из 121 задачи с ≤1
    токеном, 1335 записей reconcile_skipped:off_topic_answer за сутки, и
    элемент висит «начата» навсегда. Для таких коротких промптов ответ
    признаётся по ФАКТУ: он уже прошёл остальные гейты reconcile (не stub, не
    progressive-реплика, идёт после этой задачи до следующего сообщения
    пользователя, один ответ закрывает ровно одну задачу).
    """
    toks = _reconcile_tokens(prompt)
    if not toks:
        return True
    return len([t for t in toks if t not in _RECONCILE_GENERIC_TOKENS]) <= 1



def _user_message_continues_task(task: str, message: str) -> bool:
    """DEC24_RETRY_STORM_SAME_TASK.

    «спасибо» после дубля — продолжение (DEC13). Следующая задача очереди
    приходит как `[Replying to: ...]` без пересечения с этой задачей — нет.
    Системные отметки о капе — тоже нет.
    """
    raw = message or ""
    low = raw.lower().lstrip()
    if not low:
        return False
    head = low[:240]
    if (
        head.startswith("[system")
        or "[context compaction" in head
        or "you've reached the maximum" in head
        or "operation interrupted" in head
        or "maximum number of tool-calling iterations" in head
    ):
        return False
    if (
        low.startswith("[replying to:")
        and not _topical_overlap(task, raw)
        # DEC28_SHORT_PROMPT_TOPICAL: у задачи с ≤1 отличительным токеном
        # («доделай», «Чини») overlap недоказуем — [Replying to: …] после
        # ответа считаем продолжением разговора, а не новой темой.
        and not _topical_gate_vacuous(task)
    ):
        return False
    return True


def reconcile_delivered(
    session_key: str,
    *,
    min_age_s: float = RECONCILE_MIN_AGE_S,
    force: bool = False,
) -> int:
    """Mark spool items whose answer is already in the transcript as served.

    Returns the number of items reconciled. Fail-closed: any error (missing DB,
    locked file, unexpected schema) returns 0 and never unserves an item.
    """
    global _LAST_RECONCILE
    now = time.time()
    if not force and now - _LAST_RECONCILE < RECONCILE_THROTTLE_S:
        return 0
    _LAST_RECONCILE = now
    try:
        items = [
            x for x in _read()
            if isinstance(x, dict)
            and str(x.get("session_key")) == str(session_key)
            and not x.get("served_at")
            and str(x.get("text") or "").strip()
            and now - float(x.get("created_at") or 0.0) >= min_age_s
        ]
    except Exception:
        return 0
    # DEC24_RECONCILE_SKIP_INFLIGHT: элемент, который ПРЯМО СЕЙЧАС в работе,
    # сверять нельзя. Живой случай 24.12 08:33: элемент 530982a746a3 (qtlib)
    # шёл в ходе — после закрытия в его сессии ещё шли tool_calls по qtlib.py —
    # а reconcile_delivered закрыл его как reconciled_after_retry_storm по
    # «copies=4 continued»: ход, продолжающий работу, выглядит как
    # retry-шторм, а следующий user-row появляется только после финала.
    #
    # Сигнал — процессный _started (id впрыснут в живой адаптер), НЕ
    # metadata.queue_started_at: эта метка durable и переживает рестарты, живой
    # замер 24.12 показал её у 136 из 138 pending (самая старая — 4.5 суток), то
    # есть гейт по metadata выключил бы сверку целиком.
    try:
        # DEC25_DISPATCH_MARK: только реально взятые ходом. ``_started`` содержит
        # и восстановленные при рестарте (идемпотентность restore), то есть
        # после рестарта 121 элемент выглядел «в работе» и сверка глушилась
        # целиком (живой замер 25.12: 471 reconcile_skipped за сутки, 1 закрытие).
        items = [x for x in items if str(x.get("id")) not in _in_flight]
    except Exception:
        pass
    if not items:
        return 0
    import sqlite3
    from hermes_constants import get_hermes_home

    db_path = get_hermes_home() / "state.db"
    if not db_path.exists():
        return 0
    done = 0
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except Exception:
        return 0
    try:
        con.execute("PRAGMA busy_timeout=3000")
        row = con.execute("SELECT MAX(id) FROM messages").fetchone()
        high = int(row[0] or 0)
        low = max(0, high - RECONCILE_WINDOW_ROWS)
        # Два одинаковых текста в очереди ("доделай всё" дважды) — два разных
        # ответа: раздаём совпадения по одному, от раннего к позднему.
        used: dict[str, set[int]] = {}
        # DEC13_ONE_ANSWER_ONE_TASK: один assistant-ответ может закрыть только
        # одну запись. Раньше повторённый блок «кто дал мусор» (4012 символов)
        # удовлетворял _topical_overlap у пяти разных задач и закрывал все.
        used_answers: set[int] = set()
        for item in items:
            text = str(item.get("text") or "").strip()
            # Транскрипт хранит текст в КОНЦЕ строки (перед ним может стоять
            # префикс "[Replying to: ...]"), поэтому anchored LIKE по хвосту,
            # а не подстрока в середине: иначе "делай" находил бы более позднее
            # "доделай всё, что осталось" и помечал не тот элемент.
            needle = _like_escape(text[-180:])
            try:
                hits = con.execute(
                    "SELECT id, session_id FROM messages "
                    "WHERE id >= ? AND role = 'user' AND content LIKE ? ESCAPE '\\' "
                    "ORDER BY id ASC LIMIT 20",
                    (low, f"%{needle}"),
                ).fetchall()
            except Exception:
                continue
            # HANDOFF_PATCH_NOV27_RECONCILE_SCAN_HITS
            # Было: брался ТОЛЬКО первый неиспользованный hit. Если его ответ
            # не проходил гварды (stub/off-topic/dup), элемент молча оставался
            # pending, хотя ниже в окне были другие совпадения с валидным
            # ответом. Теперь перебираем все hits подряд до первого успеха.
            seen = used.setdefault(text, set())
            for hit in [h for h in hits if int(h[0]) not in seen]:
                seen.add(int(hit[0]))
                # HANDOFF_PATCH_NOV20_RECONCILE_BOUNDARY: the answer must arrive
                # BEFORE the user's NEXT message.  Without an upper bound any later
                # answer in the same session satisfied `id > uid`, so a batch of
                # prompts got closed by an answer that belonged to the LAST one:
                # 2026-11-20 10:14:27, 21 items closed in one tick, 14 of them by an
                # answer to a different prompt (e.g. "посмотри апстрим моста" sat
                # unanswered while the reply discussed agent.mukhach.com).  A prompt
                # whose next user message precedes any answer was interrupted, not
                # answered: fail closed and leave it for an explicit ack.
                try:
                    nxt = con.execute(
                        "SELECT MIN(id) FROM messages "
                        "WHERE session_id = ? AND role = 'user' AND id > ?",
                        (hit[1], hit[0]),
                    ).fetchone()
                except Exception:
                    continue
                upper = int(nxt[0]) if nxt and nxt[0] is not None else None
                try:
                    answered = con.execute(
                        "SELECT id, content FROM messages WHERE session_id = ? AND role = 'assistant' "
                        "AND id > ? AND (? IS NULL OR id < ?) "
                        "AND content IS NOT NULL AND length(content) > 0 "
                        "AND coalesce(finish_reason, '') IN ('stop', 'length', 'end_turn') "
                        "ORDER BY id ASC LIMIT 1",
                        (hit[1], hit[0], upper, upper),
                    ).fetchone()
                except Exception:
                    answered = None
                if not answered:
                    continue
                # HANDOFF_PATCH_NOV26_RECONCILE_GUARDS: транскрипт — не доказательство
                # доставки.  До этой правки item закрывался по ЛЮБОМУ assistant-ответу
                # между вставкой промпта и следующим сообщением пользователя:
                #   * «Operation interrupted: waiting for model response» (finish_reason
                #     =stop) считался ответом — так закрылись 9 задач без разбора;
                #   * ответ на ДРУГУЮ задачу закрывал эту (очередь дренится цепочкой,
                #     ответы идут подряд);
                #   * при неподтверждённой доставке промпт вставлялся повторно (до 50
                #     раз), каждый раз рождая ещё один ответ, — совпадение находилось
                #     всегда, хотя пользователь не получил ничего (живой случай 26.11:
                #     oxylabs/web-api-mcp, 6 одинаковых ответов, served без доставки).
                # Три гейта ниже: заглушка не ответ, ответ должен быть про эту задачу,
                # а повторённый дословно ответ означает retry-шторм (доставка не
                # подтверждена) — такой item остаётся живым до явного ack.
                _ans_id = int(answered[0])
                _ans_text = str(answered[1] or "")
                if _ans_id in used_answers:
                    _audit(
                        "reconcile_skipped",
                        str(item.get("id")),
                        reason="answer_already_used",
                        exit_reason=f"msg={_ans_id}",
                        session_id=str(hit[1] or session_key),
                    )
                    continue
                if _is_stub_answer(_ans_text):
                    _audit(
                        "reconcile_skipped",
                        str(item.get("id")),
                        reason="stub_answer",
                        exit_reason=f"msg={_ans_id}",
                        session_id=str(hit[1] or session_key),
                    )
                    continue
                # DEC24_PROGRESSIVE_REPLY: промежуточная реплика — не ответ.
                if _is_progressive_reply(_ans_text):
                    _audit(
                        "reconcile_skipped",
                        str(item.get("id")),
                        reason="progressive_reply",
                        exit_reason=f"msg={_ans_id}",
                        session_id=str(hit[1] or session_key),
                    )
                    continue
                if not _topical_overlap(text, _ans_text) and not _topical_gate_vacuous(text):
                    _audit(
                        "reconcile_skipped",
                        str(item.get("id")),
                        reason="off_topic_answer",
                        exit_reason=f"msg={_ans_id}",
                        session_id=str(hit[1] or session_key),
                    )
                    continue
                if not _topical_overlap(text, _ans_text):
                    # DEC28_SHORT_PROMPT_TOPICAL: промпт короче доказательной
                    # длины («Чини», «доделай») — ответ признан по факту,
                    # остальные гейты (stub / progressive / boundary /
                    # один-ответ-одна-задача) уже пройдены. Пишем в аудит,
                    # чтобы такие закрытия были видны отдельно от overlap.
                    _audit(
                        "reconcile_short_prompt_accepted",
                        str(item.get("id")),
                        reason="topical_gate_vacuous",
                        exit_reason=f"msg={_ans_id}",
                        session_id=str(hit[1] or session_key),
                    )
                try:
                    _dup_row = con.execute(
                        "SELECT COUNT(*), MAX(id) FROM messages WHERE role = 'assistant' "
                        "AND content = ? AND id >= ?",
                        (_ans_text, low),
                    ).fetchone()
                    _dup = int((_dup_row[0] if _dup_row else 1) or 1)
                    _dup_last_id = int((_dup_row[1] if _dup_row else _ans_id) or _ans_id)
                except Exception:
                    _dup = 1
                    _dup_last_id = _ans_id
                if _dup > 1:
                    # DEC13_RECONCILE_DUP_STORM_CONTINUATION
                    # DEC24_RETRY_STORM_SAME_TASK: «пользователь написал ещё раз»
                    # в общей сессии /q — не доказательство доставки. Нужно
                    # сообщение про ЭТУ задачу. Ответ старше явного reopen
                    # тоже не может закрыть элемент заново.
                    try:
                        _reopened_at = float((item.get("metadata") or {}).get("reopened_at") or 0)
                    except (TypeError, ValueError):
                        _reopened_at = 0.0
                    _ans_ts = 0.0
                    try:
                        _ans_ts_row = con.execute(
                            "SELECT timestamp FROM messages WHERE id = ?",
                            (_ans_id,),
                        ).fetchone()
                        if _ans_ts_row and _ans_ts_row[0] is not None:
                            _ans_ts = float(_ans_ts_row[0])
                    except Exception:
                        _ans_ts = 0.0
                    if _reopened_at and _ans_ts and _ans_ts < _reopened_at:
                        _audit(
                            "reconcile_skipped",
                            str(item.get("id")),
                            reason="answer_predates_reopen",
                            exit_reason=f"msg={_ans_id} copies={_dup}",
                            session_id=str(hit[1] or session_key),
                        )
                        continue
                    try:
                        _cont_rows = con.execute(
                            "SELECT content FROM messages WHERE role = 'user' AND id > ? "
                            "AND session_id = ? ORDER BY id ASC LIMIT 8",
                            (_dup_last_id, hit[1]),
                        ).fetchall()
                    except Exception:
                        _cont_rows = []
                    _cont = any(
                        _user_message_continues_task(text, str(r[0] or ""))
                        for r in _cont_rows
                    )
                    if not _cont:
                        _audit(
                            "reconcile_skipped",
                            str(item.get("id")),
                            reason="continuation_not_this_task",
                            exit_reason=f"msg={_ans_id} copies={_dup}",
                            session_id=str(hit[1] or session_key),
                        )
                        continue
                    if mark_served(
                        str(item.get("id")),
                        reason="reconciled_after_retry_storm",
                        exit_reason=f"transcript_has_answer copies={_dup} continued",
                        session_id=str(hit[1] or session_key),
                    ):
                        used_answers.add(_ans_id)
                        done += 1
                        break
                    continue
                # DEC30_REOPEN_STAYS_OPEN: переоткрытая запись не закрывается
                # заново ответом, который старше reopen. В dup-ветке такая
                # защита уже была (DEC24), а в обычной — нет: после reopen
                # элемент немедленно возвращался в served по тому же самому
                # старому ответу (живой замер 30.12: 3 записи).
                try:
                    _reopened_at = float((item.get("metadata") or {}).get("reopened_at") or 0)
                except (TypeError, ValueError):
                    _reopened_at = 0.0
                if _reopened_at:
                    _ans_ts = 0.0
                    try:
                        _ans_ts_row = con.execute(
                            "SELECT timestamp FROM messages WHERE id = ?",
                            (_ans_id,),
                        ).fetchone()
                        if _ans_ts_row and _ans_ts_row[0] is not None:
                            _ans_ts = float(_ans_ts_row[0])
                    except Exception:
                        _ans_ts = 0.0
                    if _ans_ts and _ans_ts < _reopened_at:
                        _audit(
                            "reconcile_skipped",
                            str(item.get("id")),
                            reason="answer_predates_reopen",
                            exit_reason=f"msg={_ans_id}",
                            session_id=str(hit[1] or session_key),
                        )
                        continue
                if mark_served(
                    str(item.get("id")),
                    reason="reconciled_delivered_transcript",
                    exit_reason="transcript_has_answer",
                    session_id=str(hit[1] or session_key),
                ):
                    used_answers.add(_ans_id)
                    done += 1
                    break
    finally:
        con.close()
    return done


def is_served(item_id: str | None) -> bool:
    """True when the durable item is recorded as already delivered."""
    if not item_id:
        return False
    for item in _read():
        if isinstance(item, dict) and str(item.get("id")) == str(item_id):
            return bool(item.get("served_at"))
    return False


def pending_unserved() -> list[dict[str, Any]]:
    """Durable items whose work has not been delivered yet (what "(N queued)" means)."""
    return [x for x in pending() if not x.get("served_at")]


# Exit reasons that still deliver a real answer to the user.  ``text_response``
# is acked outright; ``partial_stream_recovery`` ends the turn abnormally but
# the recovered partial stream did reach the user.
#
# DEC23_CAP_CONTINUATION: ``max_iterations_reached(`` is deliberately NOT here.
# A capped turn is a PAUSE, not a delivery: the user got "не закончил, лимит
# вызовов" (measured 2026-12-23/24: 29 items closed as
# ``delivered_anomalous_exit`` in 0.24s with the same tick-reply text, three
# different tasks closed by ONE assistant row id).  Those items are unfinished
# work, so they stay pending and the gateway re-wakes them at FIFO head.
_CAP_EXIT_PREFIX = "max_iterations_reached("

_SERVED_EXIT_PREFIXES = (
    "text_response(",
    "partial_stream_recovery",
)

# nov16: a delivered answer under an UNCLASSIFIED exit must not pin the item
# forever.  The loop initialises ``_turn_exit_reason = "unknown"`` and only
# overwrites it on the paths it knows about, so a turn that delivered real text
# through any other break path leaves "unknown" (or None when finalize_turn was
# bypassed) in the result.  Measured on the live spool: 10 of 105 items were
# stuck with a delivered answer, and the gateway log carried 171
# "produced no ackable result" warnings for exactly this shape.
#
# These values stay OUT of _SERVED_EXIT_PREFIXES on purpose: they are not proof
# of delivery by themselves, they are only allowed once the result has already
# passed every delivery check (completed, no failure, no interrupt, non-empty
# final_response, not a retryable provider error).  Acknowledging them would
# DELETE the evidence, so they route to mark_served instead — the entry stays
# as an audit trail and stops counting as undone work.
_UNCLASSIFIED_EXIT_REASONS = frozenset({"", "unknown", "none", "null"})
# nov16 (HANDOFF_PATCH_NOV16_CLASSIFY_EXIT): the loop can now LABEL the
# delivered-under-an-unlabelled-exit case instead of leaving "unknown"
# (turn_finalizer.classify_unclassified_exit).  That label is still this same
# class -- locally inferred, not a provider signal -- so it routes to
# mark_served like its unlabelled ancestors and keeps the audit trail.  Without
# this entry the classified value would match NEITHER the served prefixes nor
# the unclassified set and the item would hang exactly as before.
_UNDECLARED_DELIVERY_REASON = "delivered_unclassified_exit"


def queued_turn_capped(result: Any) -> bool:
    """DEC23_CAP_CONTINUATION: True when the turn stopped because it ran out.

    ``max_iterations_reached(`` is the iteration cap, and the DEC23 wall-clock
    deadline reports through the same reason.  Either way the task was cut off
    mid-work: the user saw a limit notice, not the answer.  Such an item must
    stay pending and be re-woken at FIFO head, never marked served.
    """
    if not isinstance(result, dict):
        return False
    return str(result.get("turn_exit_reason") or "").startswith(_CAP_EXIT_PREFIX)


def queued_turn_served(result: Any) -> bool:
    """True when a queued turn delivered a real answer under an anomalous exit.

    Deliberately conservative: provider failures, interruptions and turns with
    no response at all stay pending (the fail-safe is preserved).  Only
    deliveries the user actually received stop counting as undone work.
    """
    if not isinstance(result, dict):
        return False
    if result.get("queued_first_undelivered"):
        # DEC25_UNDELIVERED_NOT_DELIVERED: the answer was produced but the
        # send failed — the user saw nothing, so this is not a delivery even
        # under an otherwise serviceable exit reason.
        return False
    if queued_turn_should_retry(result):
        return False
    if queued_turn_capped(result):
        # DEC23_CAP_CONTINUATION: a capped turn is unfinished work, whatever
        # text it produced ("Не закончил: ход прерван лимитом вызовов" is a
        # limit notice).  Never counts as delivery.
        return False
    if result.get("failed") or result.get("interrupted") is True:
        return False
    if not str(result.get("final_response") or "").strip():
        return False
    reason = str(result.get("turn_exit_reason") or "")
    if reason.startswith(_SERVED_EXIT_PREFIXES):
        return True
    # nov16: unclassified exit with a delivered answer.  Every delivery check
    # above already passed, so the only thing missing is a proven exit reason —
    # which is a diagnostics gap in the loop, not evidence of non-delivery.
    #
    # Two extra guards, because this branch is the one that could hide a real
    # failure behind a plausible-looking answer:
    #   * ``partial`` must be explicitly False, not merely falsy — a partial
    #     stream means the user saw a fragment, not the answer.
    #   * ``completed`` must be explicitly True.  ``None`` means the finalizer
    #     never reached a verdict, and guessing "delivered" there would silence
    #     exactly the case the durable ledger exists to protect.
    if result.get("partial") is not False:
        return False
    if result.get("completed") is not True:
        return False
    if reason.strip().lower() == _UNDECLARED_DELIVERY_REASON:
        return True
    return reason.strip().lower() in _UNCLASSIFIED_EXIT_REASONS
# --- /HANDOFF_PATCH_SEP15_SERVED_LEDGER ------------------------------------

# HANDOFF_PATCH_NOV21_PENDING_REASON: name the gate, don't guess it.
# ``produced no ackable result; keeping pending`` fired 240 times in the live
# gateway log (measured 2026-11-21 over /root/.hermes/logs/gateway.log) and
# never said WHICH of the four settle predicates rejected the result.  Every
# triage therefore started by guessing between ``completed``, ``interrupted``,
# ``partial`` and ``turn_exit_reason``.  This returns the first failing gate in
# the same order the settle branch evaluates them, so the next live occurrence
# names its own cause instead of requiring a code read.
def queued_turn_pending_reason(result: Any) -> str:
    """Return the predicate that keeps a queued result pending (diagnostic)."""
    if not isinstance(result, dict):
        return f"not_a_dict({type(result).__name__})"
    if queued_turn_should_retry(result):
        return "provider_error"
    if queued_turn_succeeded(result):
        return "succeeded"
    if queued_turn_served(result):
        return "served"
    if result.get("failed"):
        return f"failed={result.get('failed')!r}"
    if result.get("interrupted") is True:
        return "interrupted"
    if not str(result.get("final_response") or "").strip():
        return "empty_final_response"
    if result.get("partial") is not False:
        return f"partial={result.get('partial')!r}"
    if result.get("completed") is not True:
        return f"completed={result.get('completed')!r}"
    return f"exit_reason={str(result.get('turn_exit_reason') or '')!r}"


def pending() -> list[dict[str, Any]]:
    with _LOCK:
        return _read()


# HANDOFF_PATCH_SEP14_QUEUE_CARRYOVER: /new, /reset, auto-reset and the
# compression-exhausted reset all continue the SAME chat — the chat-scoped
# ``session_key`` survives the boundary and only ``session_id`` rotates.
# Durable /queue items are chat-scoped user work, so the gateway takes them out
# of the ledger (archiving a snapshot first) and re-attaches them to the fresh
# conversation instead of destroying them the moment the user starts over.
# --- HANDOFF_PATCH_DEC22_CARRYOVER_JOURNAL ---------------------------------
# 21.12 11:01:36 UTC: gateway.shutdown_watchdog killed the process with exit 75
# between take_session() and requeue_items(), so 64 durable /queue items left
# the ledger with nothing putting them back (audit: 64 carried_over, 0
# carried_back).  take_session() now leaves a small journal next to the ledger:
# the session_key + snapshot path.  If the process dies before the items are
# returned, the next gateway start (restore_into_runner) replays the journal and
# puts them back; a clean carry-over clears it.  The journal is written BEFORE
# the items leave the ledger (after the snapshot exists), so it can never point
# at work that was not persisted.
def _carry_journal_path() -> Path:
    p = _path()
    return p.with_name(p.name + ".carryover_pending.json")


def _write_carry_journal(session_key: str, snapshot: str | None, ids: list[str]) -> None:
    payload = {
        "ts": time.time(),
        "session_key": session_key,
        "snapshot": snapshot,
        "ids": ids,
    }
    path = _carry_journal_path()
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        _LOG.warning("carry-over journal write failed (%s): %s", session_key, exc)


def _clear_carry_journal() -> None:
    try:
        _carry_journal_path().unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def recover_pending_carryover() -> int:
    """Replay an interrupted carry-over (gateway died between take and requeue)."""
    path = _carry_journal_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return 0
    snapshot = payload.get("snapshot")
    ids = [str(x) for x in (payload.get("ids") or [])]
    items: list[dict[str, Any]] = []
    if snapshot:
        try:
            data = json.loads(Path(snapshot).read_text(encoding="utf-8"))
            items = data.get("items") if isinstance(data, dict) else data
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            items = []
    items = [it for it in (items or []) if isinstance(it, dict)]
    if ids:
        wanted = set(ids)
        items = [it for it in items if str(it.get("id")) in wanted]
    added = requeue_items(items) if items else 0
    _clear_carry_journal()
    _audit("carryover_recovered", None, session_key=payload.get("session_key"),
           count=added, journal_ids=len(ids))
    _LOG.warning(
        "carry-over journal replayed: %d item(s) returned to the durable queue "
        "(interrupted carry-over for %s)", added, payload.get("session_key"),
    )
    return added


def take_session(session_key: str, *, reason: str = "carryover") -> list[dict[str, Any]]:
    """Atomically remove and return all durable items for ``session_key``.

    The items are archived first, so a caller that fails to re-attach them
    leaves a recoverable snapshot rather than losing work.
    """
    if not session_key:
        return []
    with _LOCK:
        current = _read()
        moved = [x for x in current if x.get("session_key") == session_key]
        if not moved:
            return []
        _snap = _archive_items(session_key, moved, reason=f"carryover:{reason}")
        # DEC22: journal written while the items are still in the ledger state
        # we return below — if we die after this line, startup replays it.
        _write_carry_journal(session_key, _snap, [str(i.get("id")) for i in moved])
        rest = [x for x in current if x.get("session_key") != session_key]
        _write(rest)
        for item in moved:
            _audit("carried_over", str(item.get("id")), session_key=session_key,
                   reason=reason)
    return moved


def requeue_items(items: list[dict[str, Any]]) -> int:
    """Return previously taken items to the durable ledger (deduped by id)."""
    if not items:
        return 0
    added = 0
    with _LOCK:
        current = _read()
        known = {str(x.get("id")) for x in current}
        for item in items:
            item_id = str(item.get("id") or "")
            if not item_id or item_id in known:
                continue
            # DEC29_REQUEUE_CLEARS_STARTED: элемент вернулся в ledger — он
            # больше не «в работе».  Durable-метку queue_started_at снимал
            # только clear_started (3 call-site в run.py), а requeue_items
            # (carry-over, /new, /reset) её не трогал: замер 28.12 — 106
            # незавершённых записей с меткой и без единого
            # requeued_after_failure; панель /q рисовала 🔒 у задач, которые
            # просто ждут, а janitor (DEC17_SPOOL_STARTED_GUARD) считал их
            # занятыми.  requeue_count НЕ растёт: возврат — не retry хода.
            metadata = item.get("metadata")
            if isinstance(metadata, dict) and metadata.get("queue_started_at"):
                metadata.pop("queue_started_at", None)
                metadata["requeued_at"] = time.time()
            _in_flight.discard(item_id)
            current.append(item)
            known.add(item_id)
            added += 1
            _audit("carried_back", item_id, session_key=item.get("session_key"))
        if added:
            _write(current)
    return added


def carry_over_requeue(runner: Any, items: list[dict[str, Any]]) -> int:
    """Re-attach carried-over items to a live runner across a chat boundary.

    Durability first (the items go back into the ledger), then the live FIFO so
    the very next drain in this process can run them in order.  Keeps the
    original source routing and the Telegram reply anchor from the item.
    """
    # oct13 (served-resurrection fix): an already-served item must never be
    # re-injected into the live FIFO.  ``take_session`` returns the whole
    # ledger slice for the session — including entries marked ``served_at`` by
    # ``mark_served`` — so without this filter every session boundary
    # (/new, /reset, auto-reset) resurrects tasks the user already received
    # answers to, and they are worked a second time.  Mirrors the guard
    # ``restore_into_runner`` already has.
    all_items = [it for it in (items or []) if it]
    live_items = []
    skipped_served = 0
    for it in all_items:
        if it.get("served_at"):
            skipped_served += 1
            _audit(
                "carryover_skipped_served",
                str(it.get("id")),
                session_key=it.get("session_key"),
            )
            continue
        live_items.append(it)
    if skipped_served:
        _LOG.info(
            "carry-over skipped %d already-served item(s) for live injection; "
            "kept in the carry-over archive as settled evidence",
            skipped_served,
        )
    if not all_items:
        return 0
    # HANDOFF_PATCH_OCT14_NO_SERVED_REQUEUE_REVERTED: the oct13 fix contract is
    # explicit — ``requeue_items(all_items)`` puts the WHOLE taken slice back
    # into the durable ledger so served entries remain as settled
    # evidence/audit trail, and ONLY the unserved ``live_items`` are injected
    # into the live FIFO.  ``take_session`` removes the slice from the ledger
    # (after archiving a snapshot), so the slice must be returned to the ledger
    # or the settled evidence disappears; a 2026-10-14 attempt to requeue only
    # ``live_items`` was reverted for exactly this reason.  The pending-count
    # and /queue banner no longer see served entries because they filter on
    # ``served_at`` (see ``pending_unserved`` + HANDOFF_PATCH_OCT14_QUEUE_BANNER_COUNT),
    # not because the ledger drops them.
    requeue_items(all_items)
    # DEC22: the slice is back in the ledger — a crash from here on no longer
    # loses work, so the journal can be dropped.
    _clear_carry_journal()
    items = live_items
    if not items:
        return 0
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    injected = 0
    for item in items:
        try:
            source = SessionSource.from_dict(item["source"])
            session_key = str(item.get("session_key") or "")
            if not session_key:
                continue
            adapter = runner._adapter_for_source(source)
            if adapter is None:
                # No live adapter: the item stays durable and is restored on
                # the next gateway start / adapter connect.
                continue
            metadata = dict(item.get("metadata") or {})
            metadata["queue_id"] = str(item.get("id"))
            # NOV22_CARRYOVER_PMID: carry_over_requeue injected a live event
            # WITHOUT the durable platform message id, while restore_into_runner
            # (the restart path) does attach it.  That asymmetry is why a
            # carried-over turn persisted its user row with no
            # platform_message_id and `q-spool-served-reconcile --classify`
            # could never prove delivery for it: live evidence came back
            # "pm-якоря нет в транскрипте: platform_message_id не пишется у
            # user-строк" (measured: 14 of 15 unserved items, only the one with
            # no pmid at all reported a different reason).  Same fallback chain
            # as the restore path so both entry points stamp the same id.
            _co_pmid = item.get("platform_message_id")
            if _co_pmid is None:
                _co_pmid = metadata.get("queue_reply_anchor") or getattr(
                    source, "message_id", None
                )
            if _co_pmid is not None:
                metadata["queue_platform_message_id"] = str(_co_pmid)
            anchor = metadata.get("queue_reply_anchor")
            if anchor is None:
                anchor = getattr(source, "message_id", None)
            quoted_id = metadata.get("quoted_message_id")
            quoted_text = metadata.get("quoted_message_text")
            event = MessageEvent(text=str(item.get("text") or ""),
                                 source=source, metadata=metadata,
                                 media_urls=[str(u) for u in (item.get("media_urls") or [])],
                                 media_types=[str(t) for t in (item.get("media_types") or [])],
                                 message_id=str(anchor) if anchor is not None else None,
                                 reply_to_message_id=str(quoted_id) if quoted_id is not None else None,
                                 reply_to_text=str(quoted_text) if quoted_text is not None else None,
                                 reply_to_author_id=(str(metadata["quoted_author_id"])
                                                     if metadata.get("quoted_author_id") is not None else None),
                                 reply_to_author_name=(str(metadata["quoted_author_name"])
                                                       if metadata.get("quoted_author_name") is not None else None))
            runner._enqueue_fifo(session_key, event, adapter)
            with _LOCK:
                _started.add(str(item.get("id")))
            # DEC25_DISPATCH_MARK: восстановление — не «взято в работу».
            mark_restored(str(item.get("id")))
            injected += 1
        except Exception:
            _LOG.warning("Failed to re-attach carried-over queue item", exc_info=True)
    if injected:
        _audit("carryover_reattached", None, count=injected)
    return injected


def backfill_reply_anchors() -> int:
    """Repair legacy durable Telegram items written before anchor persistence."""
    changed = 0
    with _LOCK:
        items = _read()
        for item in items:
            source = item.get("source") or {}
            metadata = item.setdefault("metadata", {})
            if (
                isinstance(source, dict)
                and isinstance(metadata, dict)
                and metadata.get("queue_reply_anchor") is None
                and str(source.get("platform") or "").lower() == "telegram"
            ):
                # DEC11_QUEUE_ANCHOR_PMID_PRIORITY: prefer the item's own
                # platform message id over session-level source.message_id,
                # which may already point at a newer FIFO item.
                _anchor_pmid = item.get("platform_message_id") or source.get("message_id")
                if _anchor_pmid is not None:
                    metadata["queue_reply_anchor"] = str(_anchor_pmid)
                    changed += 1
        if changed:
            _write(items)
            _audit("reply_anchors_backfilled", count=changed)
    return changed


def restore_into_runner(runner: Any, session_key: str | None = None) -> int:
    """Rebuild live FIFO events after adapters have connected.

    DEC11_QUEUE_SPOOL_AFTER_TURN: ``session_key`` narrows the rebuild to one
    session. A post-turn drain uses it to recover items whose in-memory
    projection was dropped (stale-holder lease break / invalidated run
    generation) without walking every pending item in the spool.
    """
    restored = 0
    # DEC22_CARRYOVER_JOURNAL: if the previous process died between
    # take_session() and requeue_items(), return those items before rebuilding
    # the live FIFO.  Cheap no-op (one stat) when no journal is pending.
    try:
        recovered = recover_pending_carryover()
        if recovered:
            _LOG.info("Recovered %d item(s) from an interrupted carry-over", recovered)
    except Exception:
        _LOG.warning("carry-over journal replay failed", exc_info=True)
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    for item in pending():
        if session_key is not None and str(item.get("session_key") or "") != str(session_key):
            continue
        try:
            item_id = str(item["id"])
            # ``restore_into_runner`` can be called more than once during
            # startup/reconnect.  The durable ledger is already the source
            # of truth; injecting the same item again would duplicate the
            # live projection and inflate the user-facing ``N queued`` count.
            # This guard is process-local so a genuinely crashed turn is
            # still restored by the next gateway process.
            with _LOCK:
                if item_id in _started:
                    continue
                if item.get("served_at"):
                    # SEP15_SERVED_LEDGER: already delivered - settled
                    # evidence, not pending work; never inject it again.
                    continue
                # DEC25_WORKER_CLAIM_RESPECT: параллельный воркер
                # (q-worker.py) уже захватил эту запись и исполняет её сам.
                # Без этой проверки гейтвей подхватил бы ту же задачу и
                # выполнил её второй раз. Захват протухает (CLAIM_TTL),
                # поэтому упавший воркер не блокирует запись навсегда.
                _cm = item.get("metadata") or {}
                if _cm.get("claimed_by"):
                    _cts = _cm.get("claimed_at")
                    try:
                        _alive = (time.time() - float(_cts)) <= 7200
                    except (TypeError, ValueError):
                        _alive = False
                    if _alive:
                        continue

            source = SessionSource.from_dict(item["source"])
            adapter = runner._adapter_for_source(source)
            if adapter is None:
                continue
            # DEC10_SPOOL_PMID_SETTLE: a durable item whose inbound message
            # already produced an answer in the transcript is settled — never
            # restore it again. dec10 replay loop: row mid=199879 was restored
            # after every restart, and each restore quoted the stale complaint
            # instead of the task. Only old rows are eligible (fresh rows may
            # still be waiting for their turn).
            # DEC11_ANSWER_PROOF_SETTLE: the probe used has_platform_message_id(),
            # which matches the *user* row the gateway writes on accept — so on
            # every restart the whole pending FIFO was settled as answered
            # (dec11 04:57: 8 tasks -> 0). Require an assistant row AFTER the
            # user row; when the stronger probe is unavailable, do not settle.
            _probe_pmid = item.get("platform_message_id")
            _probe_age = time.time() - float(item.get("created_at") or 0)
            if _probe_pmid and _probe_age > 600:
                try:
                    _store = getattr(runner, "session_store", None)
                    _entry = (
                        _store.lookup_by_session_key(item["session_key"])
                        if _store is not None else None
                    )
                    _sid = getattr(_entry, "session_id", None)
                    _db = getattr(runner, "_session_db", None)
                    _probe_hit, _probe_name = _answer_probe(
                        _db, _sid, _probe_pmid
                    )
                    # DEC11_SETTLE_PROBE_LOG: после dec11 очередь дважды
                    # оседала, поэтому решение по каждому элементу обязано
                    # быть видно в логе: какой пробой, каким sid, какой pmid.
                    _LOG.info(
                        "DEC11_SETTLE_PROBE id=%s pmid=%s sid=%s probe=%s hit=%s",
                        item_id, _probe_pmid, _sid,
                        _probe_name, _probe_hit,
                    )
                    if _probe_hit:
                        mark_served(
                            item_id, reason="pmid_in_transcript", session_id=_sid,
                        )
                        with _LOCK:
                            _started.add(item_id)
                        continue
                except Exception:
                    _LOG.debug(
                        "DEC10_SPOOL_PMID_SETTLE probe failed", exc_info=True,
                    )
            # DEC12_ANSWERED_TEXT_SETTLE: платформенный pmid не доезжает до
            # assistant-row (0 из 6177 на dec12), поэтому pmid-проба выше слепа
            # и уже отвеченный элемент восстанавливался после каждого рестарта
            # (dec11-12: один и тот же ответ уходил 4 раза — 07:36, 12:35,
            # 17:31, 04:44; в спуле висело 8 отвеченных unserved).
            # Текст вопроса — стабильный ключ: элемент хранит ровно тот текст,
            # что лёг user-строкой. Ответ = assistant после этой строки.
            if _probe_age > 600:
                try:
                    _store_t = getattr(runner, "session_store", None)
                    _entry_t = (
                        _store_t.lookup_by_session_key(item["session_key"])
                        if _store_t is not None else None
                    )
                    _sid_t = getattr(_entry_t, "session_id", None)
                    _db_t = getattr(runner, "_session_db", None)
                    _raw_t = getattr(_db_t, "_db", None) or _db_t
                    _text_probe = getattr(_raw_t, "has_answer_for_user_text", None)
                    _text_body = getattr(_raw_t, "answer_for_user_text", None)
                    _answered = False
                    if _sid_t and callable(_text_body):
                        # HANDOFF_PATCH_DEC13_GARBAGE_SETTLE: близнец
                        # has_answer_for_user_text, но отдаёт тело ответа.
                        # Задача не считается сделанной, если ответ — мусор
                        # (китайско-русская каша с HTTP 200, dec13 07:33).
                        _ans_body = _text_body(
                            str(_sid_t),
                            str(item.get("text") or ""),
                            float(item.get("created_at") or 0.0) - 60.0,
                        )
                        if _ans_body:
                            try:
                                from gateway.response_filters import (
                                    is_degenerate_model_output,
                                    is_degenerate_reply_notice,
                                )

                                _degenerate = is_degenerate_model_output(
                                    _ans_body,
                                    user_text=str(item.get("text") or ""),
                                ) or is_degenerate_reply_notice(_ans_body)
                            except Exception:
                                _degenerate = False
                            if _degenerate:
                                logger.warning(
                                    "Queue item %s NOT settled: reply is degenerate "
                                    "model output (%d chars) — re-queued",
                                    item_id,
                                    len(str(_ans_body)),
                                )
                            else:
                                _answered = True
                    elif _sid_t and callable(_text_probe):
                        # created_at — момент enqueue, user-строка может лечь на
                        # доли секунды раньше (приём/запись идут разными путями).
                        # Допуск 60с покрывает этот рассинхрон; точное совпадение
                        # текста по-прежнему обязательно.
                        _answered = bool(
                            _text_probe(
                                str(_sid_t),
                                str(item.get("text") or ""),
                                float(item.get("created_at") or 0.0) - 60.0,
                            )
                        )
                    if not _answered:
                        # DEC12_NO_TAIL_FALLBACK: fallback «последняя строка
                        # сессии — assistant» закрыл все 8 накопленных элементов
                        # скопом (05:23), включая НЕотвеченные: «последний ход
                        # assistant» ничего не говорит о конкретном вопросе.
                        # Единственный критерий — точный текст + реальный
                        # финальный ответ (finish_reason='stop', непустой).
                        _answered = False
                    if _answered:
                        mark_served(
                            item_id,
                            reason="answered_text",
                            exit_reason="transcript_has_answer_for_text",
                            session_id=str(_sid_t or ""),
                        )
                        with _LOCK:
                            _started.add(item_id)
                        _LOG.info(
                            "DEC12_ANSWERED_TEXT_SETTLE id=%s sid=%s", item_id, _sid_t,
                        )
                        continue
                except Exception:
                    _LOG.debug(
                        "DEC12_ANSWERED_TEXT_SETTLE probe failed", exc_info=True,
                    )
            metadata = dict(item.get("metadata") or {})
            metadata["queue_id"] = str(item["id"])
            # OCT14_PMID_DEDUP: re-attach the durable platform message id so the
            # restored turn persists its user row with a real
            # platform_message_id (dedupe by id, not text).
            _item_pmid = item.get("platform_message_id")
            if _item_pmid is None:
                _item_pmid = metadata.get("queue_reply_anchor") or getattr(
                    source, "message_id", None
                )
            if _item_pmid is not None:
                metadata["queue_platform_message_id"] = str(_item_pmid)
            # Restore the original task message id explicitly. SessionSource
            # does not reliably retain Telegram's message_id after restart.
            restored_reply_anchor = metadata.get("queue_reply_anchor")
            if restored_reply_anchor is None:
                restored_reply_anchor = getattr(source, "message_id", None)
            restored_quoted_id = metadata.get("quoted_message_id")
            restored_quoted_text = metadata.get("quoted_message_text")
            # HANDOFF_PATCH_SEP11_QUEUE_REPLY_ANCHOR: the spool keeps the
            # original platform message id inside source.message_id, but the
            # restored event used to lose it — so a queued turn answered after
            # a gateway restart replied without the native reply anchor and
            # the user could not jump to their task message. Restore it so
            # delivery replies to the user's original task message again.
            event = MessageEvent(text=str(item.get("text") or ""),
                                 source=source, metadata=metadata,
                                 media_urls=[str(u) for u in (item.get("media_urls") or [])],
                                 media_types=[str(t) for t in (item.get("media_types") or [])],
                                 message_id=str(restored_reply_anchor) if restored_reply_anchor is not None else None,
                                 reply_to_message_id=str(restored_quoted_id) if restored_quoted_id is not None else None,
                                 reply_to_text=str(restored_quoted_text) if restored_quoted_text is not None else None,
                                 reply_to_author_id=(str(metadata["quoted_author_id"])
                                                     if metadata.get("quoted_author_id") is not None else None),
                                 reply_to_author_name=(str(metadata["quoted_author_name"])
                                                       if metadata.get("quoted_author_name") is not None else None))
            runner._enqueue_fifo(item["session_key"], event, adapter)
            with _LOCK:
                _started.add(item_id)
            # DEC25_DISPATCH_MARK: восстановление — не «взято в работу».
            mark_restored(item_id)
            restored += 1
        except Exception:
            # Keep the ledger entry for the next startup; a missing adapter or
            # temporarily invalid platform must never destroy user work.
            continue
    return restored


def restore_session_into_runner(runner: Any, session_key: str) -> int:
    """DEC11_QUEUE_SPOOL_AFTER_TURN: rebuild one session's head from the spool.

    The live FIFO slot/overflow is a projection; the durable ledger is the
    truth. A turn that dies under an invalidated run generation drops the
    projection while the spool entry survives, and before this helper only a
    gateway restart ever re-read it.
    """
    return restore_into_runner(runner, session_key=session_key)
