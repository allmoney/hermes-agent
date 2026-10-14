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
# Process-local: set of queue_ids that have already been injected into a live
# adapter during THIS gateway process.  Cleared on restart, so a crashed run
# is re-injected on the next startup (at-least-once delivery).  The set only
# guards against same-process double-injection (e.g. after a /reset that
# clears live state but not the spool while the current item is mid-run).
_started: set[str] = set()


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
    """Append lifecycle evidence without copying queued message content."""
    record: dict[str, Any] = {
        "ts": time.time(),
        "event": event,
    }
    if item_id:
        record["id"] = str(item_id)
    record.update(fields)
    path = _audit_path()
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    except OSError as exc:
        # Audit evidence is best-effort: a disk problem must never break the
        # queue surface itself (enqueue/ack/clear), only its observability.
        _LOG.warning("queue audit write unavailable (%s): %s", event, exc)
        return
    try:
        # Rewrite-and-replace keeps the evidence file valid after a crash.
        prior = path.read_text(encoding="utf-8") if path.exists() else ""
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prior)
            f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        _LOG.warning("queue audit write failed (%s): %s", event, exc)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _read() -> list[dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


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


def enqueue(*, session_key: str, text: str, source: dict[str, Any],
            metadata: dict[str, Any] | None = None,
            platform_message_id: str | None = None) -> str:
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
            if (
                isinstance(safe_metadata, dict)
                and isinstance(safe_source, dict)
                and safe_metadata.get("queue_reply_anchor") is None
                and str(safe_source.get("platform") or "").lower() == "telegram"
                and safe_source.get("message_id") is not None
            ):
                safe_metadata["queue_reply_anchor"] = str(safe_source["message_id"])
            _pmid = platform_message_id
            if _pmid is None and isinstance(safe_metadata, dict):
                _pmid = safe_metadata.get("queue_platform_message_id")
            if _pmid is None and isinstance(safe_source, dict):
                _pmid = safe_source.get("message_id")
            item = {"id": item_id, "session_key": session_key,
                    "text": text, "source": safe_source,
                    "metadata": safe_metadata}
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
_PROVIDER_ERROR_FINAL_RE = re.compile(
    r"^\s*(?:⚠️\s*)?(?:provider\s+error|provider\s+authentication\s+failed|"
    r"the\s+model\s+provider\s+is\s+rate-limiting|the\s+model\s+server\s+is\s+not\s+responding)\b",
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
    """
    if not isinstance(result, dict):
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
# is acked outright; the other two end the turn abnormally but the model's
# final message (or the recovered partial stream) did reach the user.
_SERVED_EXIT_PREFIXES = (
    "text_response(",
    "max_iterations_reached(",
    "partial_stream_recovery",
)


def queued_turn_served(result: Any) -> bool:
    """True when a queued turn delivered a real answer under an anomalous exit.

    Deliberately conservative: provider failures, interruptions and turns with
    no response at all stay pending (the fail-safe is preserved).  Only
    deliveries the user actually received stop counting as undone work.
    """
    if not isinstance(result, dict):
        return False
    if queued_turn_should_retry(result):
        return False
    if result.get("failed") or result.get("interrupted") is True:
        return False
    if not str(result.get("final_response") or "").strip():
        return False
    reason = str(result.get("turn_exit_reason") or "")
    return reason.startswith(_SERVED_EXIT_PREFIXES)
# --- /HANDOFF_PATCH_SEP15_SERVED_LEDGER ------------------------------------

def pending() -> list[dict[str, Any]]:
    with _LOCK:
        return _read()


# HANDOFF_PATCH_SEP14_QUEUE_CARRYOVER: /new, /reset, auto-reset and the
# compression-exhausted reset all continue the SAME chat — the chat-scoped
# ``session_key`` survives the boundary and only ``session_id`` rotates.
# Durable /queue items are chat-scoped user work, so the gateway takes them out
# of the ledger (archiving a snapshot first) and re-attaches them to the fresh
# conversation instead of destroying them the moment the user starts over.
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
        _archive_items(session_key, moved, reason=f"carryover:{reason}")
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
            anchor = metadata.get("queue_reply_anchor")
            if anchor is None:
                anchor = getattr(source, "message_id", None)
            quoted_id = metadata.get("quoted_message_id")
            quoted_text = metadata.get("quoted_message_text")
            event = MessageEvent(text=str(item.get("text") or ""),
                                 source=source, metadata=metadata,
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
                and source.get("message_id") is not None
            ):
                metadata["queue_reply_anchor"] = str(source["message_id"])
                changed += 1
        if changed:
            _write(items)
            _audit("reply_anchors_backfilled", count=changed)
    return changed


def restore_into_runner(runner: Any) -> int:
    """Rebuild live FIFO events after adapters have connected."""
    restored = 0
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    for item in pending():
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
            source = SessionSource.from_dict(item["source"])
            adapter = runner._adapter_for_source(source)
            if adapter is None:
                continue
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
            restored += 1
        except Exception:
            # Keep the ledger entry for the next startup; a missing adapter or
            # temporarily invalid platform must never destroy user work.
            continue
    return restored
