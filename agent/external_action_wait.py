"""External-action wait state: explicit structured wait + duplicate synthetic
continuation suppression. PAIRED RUNTIME PATCH marker
``EXTERNAL_WAIT_STATE_SEP22`` (registry line below, parent-owned activation).

Design contract (bounded, fail-open, provenance-safe):

* The ONLY wait signal is a task list explicitly containing
  ``waiting_external`` items carrying non-empty ``reason`` and
  ``unblock_condition`` fields. There is no phrase matching anywhere: prose
  never becomes wait state, and the todo schema downgrades an incomplete
  waiting_external write to plain ``pending`` (work stays actionable).
* Duplicate suppression applies only to the runtime's OWN synthetic
  continuation retry (``[System: Continue now...]`` nudge marked
  ``_intent_ack_continuation_synthetic`` by the loop). User text — including
  identical wording like "перегрузил" sent again — is REAL and always
  continues; nothing is derived from message text.
* Unchanged-evidence test: the retry passes the SAME durable evidence
  revisions (user ingress, tool results, delegation, queued work) as the
  registered wait. Any change in those counters, any new task state, any
  corruption/stale/expiry condition fails OPEN — the turn proceeds and the
  stale wait row is consumed so it cannot resurrect.
* Bounded: max wait 15 minutes per registration, TTL capped at 900s, and
  repeated registration of the identical wait never re-arms it (no infinite
  retry extension). While the row is live and the evidence revisions are
  unchanged, repeated identical synthetic retries stay suppressed; the wait
  ends at expiry or on the first changed revision.
* Session identity: rows are keyed by session_id and generation; tests cover
  cross-session isolation and cross-generation non-reuse.

Modules in this repo are mirrored under /root/server-config/baselines. To
activate in the live runtime, add the registry line to
/root/server-config/cron/check-bundled-patches.sh (see module bottom).
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

RUNTIME_PATCH_MARKER = "EXTERNAL_WAIT_STATE_SEP22"
DEFAULT_WAIT_TTL_SECONDS = 300
MAX_WAIT_SECONDS = 900
MAX_TASKS = 256
_MAX_TEXT = 2000


class Origin(Enum):
    REAL_USER = "real_user"        # genuine human ingress — never suppressable
    INTERNAL_RETRY = "internal_retry"  # runtime-owned synthetic continuation


def _valid_text(value: Any) -> bool:
    return type(value) is str and 0 < len(value.strip()) <= _MAX_TEXT


def _compute_wait_digest(
    tasks: List[Dict[str, Any]], evidence: Dict[str, int]
) -> str:
    raw = json.dumps(
        {"tasks": tasks, "evidence": evidence},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_snapshot(
    tasks: List[Dict[str, Any]], evidence: Dict[str, int]
) -> tuple:
    """Strict snapshot validation for wait registration.

    All tasks must be terminal, or explicitly waiting_external with reason +
    unblock_condition. Independent pending/in_progress work makes the state
    actionable, not waitable — registration raises and the caller continues.
    """
    if type(tasks) is not list or not 0 < len(tasks) <= MAX_TASKS:
        raise ValueError("tasks must be a nonempty bounded list")
    if type(evidence) is not dict or set(evidence.keys()) != {
        "user", "tool", "delegation", "queue"
    }:
        raise ValueError("evidence must carry the four durable ingress counters")
    for key, value in evidence.items():
        if type(value) is not int or value < 0:
            raise ValueError(f"evidence[{key!r}] must be a nonnegative int")
    has_waiting = False
    for item in tasks:
        if type(item) is not dict or not _valid_text(item.get("id")):
            raise ValueError("each task needs a nonempty id")
        status = item.get("status")
        if status == "waiting_external":
            if not _valid_text(item.get("reason")) or not _valid_text(
                item.get("unblock_condition")
            ):
                raise ValueError("waiting_external requires reason and unblock_condition")
            has_waiting = True
        elif status in ("completed", "cancelled"):
            pass
        else:
            raise ValueError("independent actionable work remains")
    if not has_waiting:
        raise ValueError("no explicit external wait in task snapshot")
    return tuple(sorted((str(k), int(v)) for k, v in evidence.items()))


def extract_waiting_tasks(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deep-copy the explicitly waiting items (id/status/reason/unblock).

    Never derives anything from prose; only structured fields are returned.
    """
    waiting: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict) or item.get("status") != "waiting_external":
            continue
        reason = item.get("reason")
        unblock = item.get("unblock_condition")
        if not _valid_text(reason) or not _valid_text(unblock):
            continue
        waiting.append({
            "id": str(item.get("id")),
            "status": "waiting_external",
            "reason": reason.strip(),
            "unblock_condition": unblock.strip(),
        })
    return waiting


class ExternalActionWaitStore:
    """Durable per-session explicit wait registry. All failures fail open."""

    def __init__(self, path: Path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=0.2)
        try:
            conn.execute("PRAGMA busy_timeout=200")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def register(
        self,
        *,
        session_id: str,
        generation: str,
        tasks: List[Dict[str, Any]],
        evidence: Dict[str, int],
        ttl_seconds: int = DEFAULT_WAIT_TTL_SECONDS,
    ) -> bool:
        """Register an explicit wait for the CURRENT task generation.

        Returns False (no state change) when the identical wait for the same
        generation is already live — retries never extend an existing wait.
        Any validation/IO failure returns False (fail open: turn proceeds).
        """
        try:
            evidence_tuple = _validate_snapshot(tasks, evidence)
            session_id = str(session_id)
            if not _valid_text(session_id) or not _valid_text(generation):
                return False
            if type(ttl_seconds) is not int or not 0 < ttl_seconds <= MAX_WAIT_SECONDS:
                return False
            digest = _compute_wait_digest(tasks, dict(evidence))
            now = self.clock()
            if not math.isfinite(now):
                return False
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS external_wait_state ("
                    "session_id TEXT PRIMARY KEY, generation TEXT NOT NULL, "
                    "digest TEXT NOT NULL, evidence TEXT NOT NULL, "
                    "created REAL NOT NULL, expires REAL NOT NULL)"
                )
                row = conn.execute(
                    "SELECT generation, digest, expires FROM external_wait_state "
                    "WHERE session_id = ?", (session_id,)
                ).fetchone()
                if row and row[0] == generation and row[1] == digest and row[2] > now:
                    return False  # identical live wait — never re-arm
                conn.execute(
                    "INSERT OR REPLACE INTO external_wait_state VALUES (?,?,?,?,?,?)",
                    (session_id, str(generation), digest,
                     json.dumps(evidence_tuple, separators=(",", ":")),
                     now, now + ttl_seconds),
                )
            return True
        except Exception:
            return False

    def evaluate_synthetic_retry(
        self,
        *,
        session_id: str,
        generation: str,
        tasks: List[Dict[str, Any]],
        evidence: Dict[str, int],
        origin: Origin,
    ) -> bool:
        """Return True only to suppress an unchanged INTERNAL_RETRY.

        Fail-open matrix (returns False and CONSUMES the stale row where
        applicable):
          * no row / expired / corrupted → False;
          * different generation (session restarted/new tasks) → consume, False;
          * digest or evidence revisions differ (new user turn, new tool
            result, new delegation, queued work) → consume, False;
          * origin is REAL_USER or unknown → consume, False (defensive: user
            text never suppresses anything).
        """
        try:
            session_id = str(session_id)
            if not _valid_text(session_id):
                return False
            now = self.clock()
            if not math.isfinite(now):
                return False
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS external_wait_state ("
                    "session_id TEXT PRIMARY KEY, generation TEXT NOT NULL, "
                    "digest TEXT NOT NULL, evidence TEXT NOT NULL, "
                    "created REAL NOT NULL, expires REAL NOT NULL)"
                )
                row = conn.execute(
                    "SELECT generation, digest, evidence, expires "
                    "FROM external_wait_state WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    return False
                stored_generation, stored_digest, stored_evidence, expires = row
                if expires <= now:
                    conn.execute("DELETE FROM external_wait_state WHERE session_id = ?",
                                 (session_id,))
                    return False
                ok = False
                if origin is Origin.INTERNAL_RETRY:
                    try:
                        evidence_tuple = _validate_snapshot(tasks, evidence)
                        same_gen = stored_generation == str(generation)
                        same_evidence = (
                            json.loads(stored_evidence) == [list(x) for x in evidence_tuple]
                            or json.loads(stored_evidence) == evidence_tuple
                        )
                        same_digest = stored_digest == _compute_wait_digest(
                            tasks, dict(evidence)
                        )
                        ok = bool(same_gen and same_evidence and same_digest)
                    except Exception:
                        ok = False
                if not ok:
                    conn.execute("DELETE FROM external_wait_state WHERE session_id = ?",
                                 (session_id,))
                return ok
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Registry line to activate in /root/server-config/cron/check-bundled-patches.sh
# (parent owns the registry; add ONLY after tests pass, preserving all other
# markers):
#
# "agent/external_action_wait.py|agent_external_action_wait.py.sep22-external-wait|EXTERNAL_WAIT_STATE_SEP22"
#
# Corresponding conversation_loop.py runtime patch carries the same marker.
# ---------------------------------------------------------------------------
