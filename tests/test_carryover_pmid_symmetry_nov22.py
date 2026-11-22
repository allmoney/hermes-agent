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


def _spool_module(tmp_path, monkeypatch):
    """Import the real spool module with HERMES_DIR redirected to a sandbox."""
    monkeypatch.setenv("HERMES_DIR", str(tmp_path))
    mod_name = "gateway.queued_prompt_spool"
    sys.modules.pop(mod_name, None)
    return importlib.import_module(mod_name)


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
