"""DEC24: drain with no adapter must spool, not reject."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from gateway.run import GatewayRunner


def _runner():
    runner = object.__new__(GatewayRunner)
    runner._restart_requested = True
    runner._draining = True
    stored = {}

    def enqueue(session_key, event, adapter):
        event.metadata = event.metadata or {}
        event.metadata["queue_id"] = "qid-dec24"
        stored["key"] = session_key
        stored["adapter"] = adapter
        stored["text"] = event.text

    runner._enqueue_fifo = enqueue
    runner._adapter_for_source = lambda source: None
    runner._durable_queue_depth = lambda key, adapter=None: 1
    runner._status_action_gerund = lambda: "restarting"
    return runner, stored


def test_missing_adapter_still_spools():
    runner, stored = _runner()
    event = SimpleNamespace(text="task", source=MagicMock(), metadata=None)
    runner._queue_or_replace_pending_event("sess", event)
    assert stored["adapter"] is None
    assert stored["text"] == "task"
    assert event.metadata["queue_id"] == "qid-dec24"
