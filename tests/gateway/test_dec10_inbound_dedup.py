"""DEC10: re-delivered inbound must not start a second turn."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.run import GatewayRunner


def _runner(known=()):
    r = object.__new__(GatewayRunner)
    async def has_pmid(session_id, mid):
        return str(mid) in {str(x) for x in known}
    store = object()
    r.session_store = store
    r._async_session_store = SimpleNamespace(
        _store=store,
        has_platform_message_id=AsyncMock(side_effect=has_pmid),
    )
    return r


def _event(mid="199879", internal=False, metadata=None):
    return SimpleNamespace(message_id=mid, internal=internal, metadata=metadata or {})


ENTRY = SimpleNamespace(session_id="sess-1")


@pytest.mark.asyncio
async def test_replay_of_processed_message_is_duplicate():
    runner = _runner(known={"199879"})
    assert await runner._is_duplicate_inbound(_event(), ENTRY) is True
    runner.async_session_store.has_platform_message_id.assert_awaited_once_with("sess-1", "199879")


@pytest.mark.asyncio
async def test_new_message_is_not_duplicate():
    runner = _runner(known={"199879"})
    assert await runner._is_duplicate_inbound(_event(mid="199901"), ENTRY) is False


@pytest.mark.asyncio
async def test_missing_message_id_is_not_duplicate():
    runner = _runner(known={"199879"})
    assert await runner._is_duplicate_inbound(_event(mid=None), ENTRY) is False
    runner.async_session_store.has_platform_message_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_wake_is_exempt():
    runner = _runner(known={"199879"})
    assert await runner._is_duplicate_inbound(_event(internal=True), ENTRY) is False
    runner.async_session_store.has_platform_message_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_split_tail_resume_is_exempt():
    runner = _runner(known={"199879"})
    event = _event(metadata={"split_tail_resume": True})
    assert await runner._is_duplicate_inbound(event, ENTRY) is False


@pytest.mark.asyncio
async def test_lookup_failure_does_not_block_turn():
    runner = object.__new__(GatewayRunner)
    store = object()
    runner.session_store = store
    runner._async_session_store = SimpleNamespace(
        _store=store,
        has_platform_message_id=AsyncMock(side_effect=RuntimeError("db locked")),
    )
    assert await runner._is_duplicate_inbound(_event(), ENTRY) is False
