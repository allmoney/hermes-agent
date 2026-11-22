#!/usr/bin/env python3
"""nov22: both carry-over paths must stamp `queue_platform_message_id`.

The asymmetry this pins
-----------------------
`gateway/queued_prompt_spool.py` has TWO entry points that inject a durable
queue item into the live FIFO:

    restore_into_runner(...)   -- gateway (re)start path
    carry_over_requeue(...)    -- same-session carry-over path

`restore_into_runner` attaches the durable platform message id to the live
event metadata as `queue_platform_message_id` (marker OCT14_PMID_DEDUP).  When
`carry_over_requeue` did NOT, the carried-over turn persisted its user row with
no `platform_message_id`, and `q-spool-served-reconcile --classify` reported:

    PM-NO  pm-якоря нет в транскрипте: platform_message_id не пишется у user-строк

Live measurement that exposed it: 14 of the 15 unserved items produced exactly
that message; the 15th (which had no pm id at all) reported a different reason.
So the reconcile tool was blamed for "not finding" ids that the carry-over path
never wrote in the first place.

The contract
------------
Whatever `restore_into_runner` puts in metadata, `carry_over_requeue` must put
there too, with the same fallback chain:

    item["platform_message_id"]
      -> metadata["queue_reply_anchor"]
      -> source.message_id

This test drives the real function with a fake runner/adapter (no gateway, no
network, no live ledger) and asserts on the event the FIFO actually received.
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
import sys

import pytest

import hermes_constants


LIVE_HOME = pathlib.Path("/root/.hermes")
LIVE_GUARDED = (
    LIVE_HOME / "queued_prompts.json",
    LIVE_HOME / "queued_prompts.audit.jsonl",
    LIVE_HOME / "state" / "queue-aging-watchdog-state.json",
)


@pytest.fixture(autouse=True)
def _no_production_writes():
    """Fingerprint the live ledger before and after every test in this file.

    The HERMES_DIR typo proved that a passing test can still be a production
    incident: all five assertions were green while five fake rows landed in the
    real queue.  This guard makes that class of failure loud instead of silent.
    """
    before = {}
    for p in LIVE_GUARDED:
        try:
            before[p] = (p.stat().st_mtime_ns, p.stat().st_size)
        except OSError:
            before[p] = None
    yield
    changed = []
    for p in LIVE_GUARDED:
        try:
            after = (p.stat().st_mtime_ns, p.stat().st_size)
        except OSError:
            after = None
        if after != before[p]:
            changed.append(str(p))
    assert not changed, "TEST LEAKED INTO PRODUCTION QUEUE STATE: %s" % changed


def _spool_module(tmp_path, monkeypatch):
    """Import the real spool module with the Hermes home redirected to a sandbox.

    HERMES-HOME-NOT-DIR (nov22): the variable is ``HERMES_HOME``.  An earlier
    revision of this file set ``HERMES_DIR``, which nothing reads -- so the
    module resolved the real ``/root/.hermes`` and ``requeue_items`` persisted
    five synthetic items (``aaaa...``..``eeee...``) into the LIVE ledger.
    Measured after the leak: 5 fake unserved rows in
    ``/root/.hermes/queued_prompts.json``, all aged ~498713h because their
    ``created_at`` was a test constant.  They were closed through
    ``q_outcome.py close-batch`` with the leak recorded as evidence.

    Both names are set: ``HERMES_HOME`` because that is what
    ``hermes_constants._hermes_home_from_env`` reads, and ``HERMES_DIR``
    because older call sites and helper scripts still look at it.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_DIR", str(tmp_path))
    mod_name = "gateway.queued_prompt_spool"
    sys.modules.pop(mod_name, None)
    mod = importlib.import_module(mod_name)
    # The module may already be imported by another test in the same process;
    # reimport does not guarantee a fresh path resolution, so assert instead of
    # assuming.  A silent mismatch here is exactly what leaked last time.
    resolved = hermes_constants.get_hermes_home()
    assert pathlib.Path(resolved) == tmp_path, (
        "spool module did not honour the sandbox home: resolved %r, expected %r. "
        "Refusing to run: a test that writes to the live ledger is worse than no test."
        % (resolved, tmp_path)
    )
    return mod


class _Adapter:
    """Minimal adapter: `_adapter_for_source` only needs to return non-None."""


class _Runner:
    def __init__(self):
        self.events = []

    def _adapter_for_source(self, source):
        return _Adapter()

    def _enqueue_fifo(self, session_key, event, adapter):
        self.events.append((session_key, event))


def _item(item_id: str, pmid, metadata_anchor, source_message_id) -> dict:
    source = {
        "platform": "telegram",
        "chat_id": "210540672",
        "user_id": "210540672",
        "message_id": source_message_id,
    }
    md = {}
    if metadata_anchor is not None:
        md["queue_reply_anchor"] = str(metadata_anchor)
    item = {
        "id": item_id,
        "session_key": "telegram:210540672",
        "text": "задача из очереди",
        "source": source,
        "metadata": md,
        "created_at": 1.0,
    }
    if pmid is not None:
        item["platform_message_id"] = str(pmid)
    return item


def _drive_carry_over(mod, tmp_path, item) -> list:
    """Run carry_over_requeue over one item and return injected events.

    Real signature: ``carry_over_requeue(runner, items)`` -- the caller already
    holds the ledger slice (``take_session``), so the items are passed in, not
    read from disk.  A ledger file is still written so the requeue half has a
    durable target to return the slice to.
    """
    (tmp_path / "queued_prompts.json").write_text(
        json.dumps([item], ensure_ascii=False), "utf-8"
    )
    runner = _Runner()
    mod.carry_over_requeue(runner, [item])
    return [ev for _, ev in runner.events]


def test_carry_over_stamps_durable_pmid(tmp_path, monkeypatch):
    """The exact live shape: top-level platform_message_id present."""
    mod = _spool_module(tmp_path, monkeypatch)
    events = _drive_carry_over(mod, tmp_path, _item("a" * 32, 179564, 179564, 179564))
    assert len(events) == 1, "carry-over must inject exactly one event"
    md = events[0].metadata or {}
    assert md.get("queue_platform_message_id") == "179564", (
        "carried-over turn must stamp the durable pmid, otherwise the persisted "
        "user row gets none and reconcile reports PM-NO forever"
    )


def test_carry_over_falls_back_to_reply_anchor(tmp_path, monkeypatch):
    """No top-level pmid, but a reply anchor: still must be stamped."""
    mod = _spool_module(tmp_path, monkeypatch)
    events = _drive_carry_over(mod, tmp_path, _item("b" * 32, None, 181922, None))
    md = events[0].metadata or {}
    assert md.get("queue_platform_message_id") == "181922"


def test_carry_over_falls_back_to_source_message_id(tmp_path, monkeypatch):
    """Neither pmid nor anchor: fall back to the source message id, as restore does."""
    mod = _spool_module(tmp_path, monkeypatch)
    events = _drive_carry_over(mod, tmp_path, _item("c" * 32, None, None, 181443))
    md = events[0].metadata or {}
    assert md.get("queue_platform_message_id") == "181443"


def test_carry_over_without_any_id_does_not_invent_one(tmp_path, monkeypatch):
    """No id anywhere: the key must stay absent rather than become 'None'."""
    mod = _spool_module(tmp_path, monkeypatch)
    events = _drive_carry_over(mod, tmp_path, _item("d" * 32, None, None, None))
    md = events[0].metadata or {}
    assert "queue_platform_message_id" not in md
    assert "None" not in json.dumps(md)


def test_carry_over_keeps_queue_id(tmp_path, monkeypatch):
    """The pre-existing queue_id contract must not regress."""
    mod = _spool_module(tmp_path, monkeypatch)
    item = _item("e" * 32, 123, 123, 123)
    events = _drive_carry_over(mod, tmp_path, item)
    assert (events[0].metadata or {}).get("queue_id") == item["id"]
