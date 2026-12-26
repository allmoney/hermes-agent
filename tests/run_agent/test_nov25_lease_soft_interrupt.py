"""nov25: ожидание session-turn lease не должно терять ввод.

Инцидент: пользователь получал "Stopped waiting for another Hermes process on
this session. Your message was not processed." Gateway на занятую сессию зовёт
`interrupt(text)` БЕЗ `hard_cancel`, но lease-wait абортился по общему
`_interrupt_requested` и выбрасывал сообщение.

Контракт после фикса:
- abort ожидания — только явный /stop (`_hard_interrupt_requested`);
- мягкий interrupt паркуется в `_pending_redirect`, откуда его забирает
  conversation_loop как "User correction during the turn".
"""
from __future__ import annotations

import sys
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import run_agent  # noqa: E402


def _agent() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        _hard_interrupt_requested=threading.Event(),
        _interrupt_requested=False,
        _interrupt_message=None,
        _pending_redirect=None,
        _pending_redirect_lock=threading.Lock(),
    )


def test_soft_interrupt_does_not_abort_wait():
    a = _agent()
    a._interrupt_requested = True          # gateway: новое сообщение
    a._interrupt_message = "новое сообщение"
    assert run_agent._lease_should_abort_for(a) is False


def test_hard_cancel_aborts_wait():
    a = _agent()
    a._interrupt_requested = True
    a._hard_interrupt_requested.set()      # /stop
    assert run_agent._lease_should_abort_for(a) is True


def test_soft_interrupt_is_parked_not_lost():
    a = _agent()
    a._interrupt_requested = True
    a._interrupt_message = "поправка: считай в рублях"
    assert run_agent._park_soft_interrupt_for(a) is True
    assert a._pending_redirect == "поправка: считай в рублях"
    assert a._interrupt_requested is False
    assert a._interrupt_message is None


def test_hard_cancel_is_not_parked():
    a = _agent()
    a._interrupt_requested = True
    a._interrupt_message = "стоп"
    a._hard_interrupt_requested.set()
    assert run_agent._park_soft_interrupt_for(a) is False
    assert a._pending_redirect is None


def test_park_appends_to_existing_redirect():
    a = _agent()
    a._pending_redirect = "первая поправка"
    a._interrupt_requested = True
    a._interrupt_message = "вторая поправка"
    assert run_agent._park_soft_interrupt_for(a) is True
    assert a._pending_redirect == "первая поправка\n\nвторая поправка"


def test_park_is_idempotent():
    a = _agent()
    a._interrupt_requested = True
    a._interrupt_message = "один раз"
    assert run_agent._park_soft_interrupt_for(a) is True
    assert run_agent._park_soft_interrupt_for(a) is False
    assert a._pending_redirect == "один раз"


def test_legacy_agent_without_hard_event_keeps_old_behaviour():
    a = types.SimpleNamespace(_interrupt_requested=True, _interrupt_message="x")
    assert run_agent._lease_should_abort_for(a) is True
