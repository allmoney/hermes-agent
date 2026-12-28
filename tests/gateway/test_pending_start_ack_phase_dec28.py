"""dec28: «агент ещё запускается» должно называть причину.

Инцидент 28.12 07:47 UTC: ход стоял в ``initializing`` две минуты, пока
session-hygiene сжатие 331K-токенной истории «стримило» сводку. Пользователь
каждые 30 с видел только «⏳ Принял — агент ещё запускается (initializing)» и
не мог отличить сжатие от зависшего старта.

Теперь ``TurnState.start_phase`` несёт причину (``compressing_session`` /
``waiting_for_slot``), а ``_pending_start_ack`` подставляет её в текст.
"""

from unittest.mock import MagicMock

import pytest

from gateway.platforms.base import (
    MessageEvent,
    MessageType,
    Platform,
    SessionSource,
)


def _event(text="hello"):
    source = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="123",
        chat_type="dm",
        user_id="user1",
    )
    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=source,
        message_id="m1",
    )


def _runner():
    from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL

    runner = object.__new__(GatewayRunner)
    state = runner._session_state("sk-1")
    state.turn.agent = _AGENT_PENDING_SENTINEL
    state.turn.started_ts = 1.0
    return runner, state, _AGENT_PENDING_SENTINEL


def test_ack_without_phase_is_unchanged(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, _state, _ = _runner()
    text = runner._pending_start_ack("sk-1", _event())
    assert text == (
        "⏳ Принял — агент ещё запускается (initializing). "
        "Сообщение пойдёт следующим, как только слот освободится."
    )


def test_ack_names_compressing_session(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, state, _ = _runner()
    state.turn.start_phase = "compressing_session"
    text = runner._pending_start_ack("sk-1", _event())
    assert "сжимаю историю" in text
    assert text.startswith("⏳ Принял — агент ещё запускается (initializing — ")


def test_ack_names_waiting_for_slot(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, state, _ = _runner()
    state.turn.start_phase = "waiting_for_slot"
    text = runner._pending_start_ack("sk-1", _event())
    assert "жду освобождения слота" in text


def test_ack_for_q_command_keeps_queue_wording(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, state, _ = _runner()
    state.turn.start_phase = "compressing_session"
    text = runner._pending_start_ack("sk-1", _event("/q"))
    assert "Задача в очереди" in text
    assert "сжимаю историю" in text


def test_unknown_phase_falls_back_to_plain_initializing(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, state, _ = _runner()
    state.turn.start_phase = "something-else"
    text = runner._pending_start_ack("sk-1", _event())
    assert "(initializing)." in text


def test_ack_is_debounced_within_30s(monkeypatch):
    monkeypatch.delenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", raising=False)
    runner, state, _ = _runner()
    state.turn.start_phase = "compressing_session"
    assert runner._pending_start_ack("sk-1", _event()) is not None
    assert runner._pending_start_ack("sk-1", _event()) is None


def test_turn_state_clear_resets_start_phase():
    from gateway.session_state import TurnState

    turn = TurnState(start_phase="compressing_session", agent=object(), started_ts=5.0)
    turn.clear()
    assert turn.start_phase == ""
    assert turn.agent is None
