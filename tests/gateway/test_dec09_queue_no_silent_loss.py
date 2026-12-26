"""dec09: /q must never be lost silently.

Two paths in the /queue handler dropped a task while still telling the user
"Queued for the next turn":

  1. `_enqueue_fifo` returned BEFORE the durable spool write when the transport
     adapter was momentarily unregistered (Telegram polling reconnect). No
     spool row, no ledger event, no log.
  2. `_busy_queue_command` acked unconditionally — it never checked that a
     spool queue_id was actually produced.

Marker contract: DEC09_QUEUE_NO_SILENT_LOSS / DEC09_QUEUE_ADAPTER_MISSING /
DEC09_QUEUE_ACK_WITHOUT_SPOOL (protected by check-bundled-patches.sh).
"""
import asyncio
import types

import pytest

from gateway.run import GatewayRunner


def _runner():
    """Bare runner: the two methods under test touch only these attributes."""
    r = object.__new__(GatewayRunner)
    r._reply_anchor_for_event = lambda ev: None
    return r


def _event(text="do the thing"):
    ev = types.SimpleNamespace(
        metadata={},
        source=types.SimpleNamespace(to_dict=lambda: {"platform": "telegram"}),
        message_id="42",
        reply_to_message_id=None,
        reply_to_text=None,
        reply_to_author_id=None,
        reply_to_author_name=None,
    )
    return ev


def test_enqueue_fifo_persists_when_adapter_missing(monkeypatch):
    """adapter=None must still publish to the spool (was a silent early return)."""
    from gateway import queued_prompt_spool

    seen = {}

    def fake_enqueue(**kwargs):
        seen.update(kwargs)
        return "qid-dec09"

    monkeypatch.setattr(queued_prompt_spool, "enqueue", fake_enqueue)

    ev = _event()
    _runner()._enqueue_fifo("agent:main:telegram:dm:1", ev, None)

    assert seen, "durable enqueue was skipped with adapter=None"
    assert seen["session_key"] == "agent:main:telegram:dm:1"
    assert seen["text"] == ""
    assert ev.metadata["queue_id"] == "qid-dec09"


@pytest.mark.asyncio
async def test_busy_queue_command_refuses_false_ack(monkeypatch):
    """No spool row -> an explicit failure, never "Queued"."""
    r = _runner()
    r._adapter_for_source = lambda src: None  # transport momentarily gone

    event = types.SimpleNamespace(
        get_command_args=lambda: "do the thing",
        media_urls=[],
        message_type=None,
        source=types.SimpleNamespace(),
        raw_message=None,
        message_id="42",
        reply_to_message_id=None,
        reply_to_text=None,
        reply_to_author_id=None,
        reply_to_author_name=None,
        reply_to_is_own_message=False,
        auto_skill=None,
        channel_prompt=None,
        channel_context=None,
        internal=False,
        timestamp=None,
    )

    out = await r._busy_queue_command(event, "agent:main:telegram:dm:1", event.source)

    assert "Queued" not in out, f"false ack returned: {out!r}"
    assert "НЕ встала в очередь" in out


def test_enqueue_fifo_wake_without_loop_does_not_raise(monkeypatch):
    """Wake is best-effort: no running loop must not raise.

    A synchronous caller outside the gateway's asyncio loop used to die in the
    post-spool wake (asyncio.create_task -> RuntimeError: no running event
    loop), masking the FIFO assertions. The durable spool row is written before
    the wake, so skipping the wake with no loop still leaves the item queued.
    """
    from gateway import queued_prompt_spool

    monkeypatch.setattr(queued_prompt_spool, "enqueue", lambda **k: "qid-wake")

    ev = _event()

    # No pytest-asyncio marker on this test -> no running loop is guaranteed by
    # the assertion itself.
    with pytest.raises(RuntimeError):
        asyncio.get_running_loop()

    # Must not raise despite there being no loop.
    _runner()._enqueue_fifo("agent:main:telegram:dm:1", ev, None)
    assert ev.metadata["queue_id"] == "qid-wake"
