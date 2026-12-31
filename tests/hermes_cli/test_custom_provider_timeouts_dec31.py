"""dec31: per-provider таймауты для ``custom:<name>`` из легаси-списка.

Дефект (dec23/dec24, «вечная аренда хода»): `custom_providers` — это СПИСОК
записей, а `hermes_cli/timeouts.py` искал только в `providers`-словаре. Для
`custom:llm-pool` (локальный агрегатор :9120) оба геттера возвращали None →
неявный дефолт 90 с → локальный endpoint short-circuit (`is_local_endpoint`)
превращал его в ``inf`` → stale-watchdog разоружён, read=None → запрос висит
сколько угодно, а фоновый refresh продлевает turn-lease каждые 60 с.

Фикс: `_custom_provider_entry()` + `_provider_config_for()` в
`hermes_cli/timeouts.py`; оба геттера читают запись из списка.

Замок держит именно резолв: без него `stale_timeout_seconds: 300` в
`custom_providers` снова стал бы невидим и вернул ``inf``.
"""
from __future__ import annotations

from hermes_cli import config as config_mod
from hermes_cli.timeouts import (
    get_provider_request_timeout,
    get_provider_stale_timeout,
)


def _config(monkeypatch, payload: dict) -> None:
    monkeypatch.setattr(config_mod, "load_config_readonly", lambda: payload)


def test_custom_provider_list_stale_timeout_resolves(monkeypatch):
    """`custom:llm-pool` из custom_providers-списка отдаёт свой stale-таймаут."""
    _config(monkeypatch, {
        "providers": {},
        "custom_providers": [{
            "name": "llm-pool",
            "base_url": "http://127.0.0.1:9120/v1",
            "model": "llm-pool-model",
            "stale_timeout_seconds": 300,
        }],
    })
    assert get_provider_stale_timeout("custom:llm-pool", "llm-pool-model") == 300.0


def test_custom_provider_list_request_timeout_resolves(monkeypatch):
    """Тот же резолв у request-геттера (оба переведены на _provider_config_for)."""
    _config(monkeypatch, {
        "providers": {},
        "custom_providers": [{
            "name": "llm-pool",
            "base_url": "http://127.0.0.1:9120/v1",
            "model": "llm-pool-model",
            "request_timeout_seconds": 120,
        }],
    })
    assert get_provider_request_timeout("custom:llm-pool", "llm-pool-model") == 120.0


def test_custom_provider_list_per_model_stale_override(monkeypatch):
    """models.<model>.stale_timeout_seconds сильнее уровня записи."""
    _config(monkeypatch, {
        "providers": {},
        "custom_providers": [{
            "name": "llm-pool",
            "stale_timeout_seconds": 300,
            "models": {"llm-pool-model": {"stale_timeout_seconds": 45}},
        }],
    })
    assert get_provider_stale_timeout("custom:llm-pool", "llm-pool-model") == 45.0


def test_providers_dict_still_wins_and_unknown_is_none(monkeypatch):
    """Словарь providers по-прежнему приоритетнее; неизвестный custom — None."""
    _config(monkeypatch, {
        "providers": {"custom:llm-pool": {"stale_timeout_seconds": 111}},
        "custom_providers": [{
            "name": "llm-pool",
            "stale_timeout_seconds": 300,
        }],
    })
    assert get_provider_stale_timeout("custom:llm-pool", "llm-pool-model") == 111.0
    assert get_provider_stale_timeout("custom:no-such", "m") is None
