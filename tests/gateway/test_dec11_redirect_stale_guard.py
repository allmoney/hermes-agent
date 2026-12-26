"""DEC11_REDIRECT_STALE_GUARD: сообщение не должно уходить в redirect хода,
который уже не применит его.

Регресс (dec11, 14:08 и 14:21): два сообщения пользователя пришли, пока ход
висел на terminal-команде 3.5 часа. Busy-путь выбрал redirect (interrupt-mode
+ _supports_active_turn_redirect), текст лёг в _pending_redirect активного
агента. Ход сняли stale-eviction'ом в 15:31 — redirect так и не применился
(он применяется только на следующей итерации), в спуле записей нет, в
транскрипте user-строк нет. Задачи исчезли бесследно.

Фикс: redirect разрешён только для СВЕЖЕГО хода (<= 120 c). Затянувшийся ход
уводит сообщение в durable FIFO (_queue_or_replace_pending_event -> спул),
откуда оно переживёт рестарт и eviction.
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.platforms.base import MessageType, Platform
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL
from gateway.session_state import SessionState, TurnState


def _runner():
    r = object.__new__(GatewayRunner)
    r._draining = False
    r._busy_text_mode = "interrupt"
    r._busy_text_modes_by_profile = {}
    r._is_user_authorized = lambda _src: True
    r._effective_busy_input_mode = lambda _src: "interrupt"
    r._effective_busy_text_mode = lambda _src: "interrupt"
    r._busy_profile_name_for_source = lambda _src: ""
    r._adapter_for_source = lambda _src: MagicMock()
    r._reply_anchor_for_event = lambda _ev: None
    r._thread_metadata_for_source = lambda *_a, **_k: {}
    r._agent_has_active_subagents = lambda _agent: False
    r._session_has_compression_in_flight = AsyncMock(return_value=False)
    return r


def _state(age_s: float, agent=None):
    st = SessionState()
    st.turn = TurnState()
    st.turn.agent = agent
    st.turn.started_ts = time.time() - age_s if age_s is not None else 0.0
    return st


def _event(text="задача"):
    return SimpleNamespace(
        text=text,
        message_type=MessageType.TEXT,
        media_urls=[],
        media_types=[],
        metadata={},
        internal=False,
        allow_gateway_control=True,
        get_command=lambda: None,
        source=SimpleNamespace(chat_id="1", platform=Platform.TELEGRAM, chat_type="dm"),
    )


def test_fresh_turn_allows_redirect():
    r = _runner()
    assert r._turn_fresh_for_redirect(_state(10)) is True


def test_stale_turn_blocks_redirect():
    r = _runner()
    assert r._turn_fresh_for_redirect(_state(3600)) is False


def test_no_turn_blocks_redirect():
    r = _runner()
    assert r._turn_fresh_for_redirect(_state(None)) is False
    assert r._turn_fresh_for_redirect(None) is False


@pytest.mark.asyncio()
async def test_stale_turn_queues_durably_instead_of_redirect(monkeypatch):
    """Старый ход: redirect НЕ вызывается, событие уходит в durable FIFO."""
    import gateway.run as run_mod

    r = _runner()
    agent = MagicMock()
    agent._supports_active_turn_redirect = True
    agent.redirect = MagicMock(return_value=True)
    state = _state(3600, agent=agent)

    monkeypatch.setattr(r, "_peek_session_state", lambda _k: state, raising=False)
    queued = []
    monkeypatch.setattr(
        r, "_queue_or_replace_pending_event",
        lambda key, ev: queued.append((key, ev)), raising=False,
    )
    ev = _event()

    handled = await r._handle_active_session_busy_message(ev, "sess")

    assert agent.redirect.called is False, "redirect не должен звать затянувшийся ход"
    assert queued and queued[0][0] == "sess"
    assert handled is True


@pytest.mark.asyncio()
async def test_fresh_turn_still_redirects(monkeypatch):
    """Свежий ход: redirect работает как раньше, FIFO не трогаем."""
    import gateway.run as run_mod

    r = _runner()
    agent = MagicMock()
    agent._supports_active_turn_redirect = True
    agent.redirect = MagicMock(return_value=True)
    state = _state(5, agent=agent)

    monkeypatch.setattr(r, "_peek_session_state", lambda _k: state, raising=False)
    queued = []
    monkeypatch.setattr(
        r, "_queue_or_replace_pending_event",
        lambda key, ev: queued.append((key, ev)), raising=False,
    )
    ev = _event()

    handled = await r._handle_active_session_busy_message(ev, "sess")

    assert agent.redirect.called is True
    assert queued == []
    assert handled is True
