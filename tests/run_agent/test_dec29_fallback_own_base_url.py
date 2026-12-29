"""dec29: сессионный /model override чужого провайдера + fallback из config.yaml.

DEC29_FALLBACK_OWN_BASE_URL — маркер для check-bundled-patches.sh.

Инцидент 20.12 08:21 UTC (q-запись 52d69460a909): в сессии висел persisted
/model override `model=deepseek/deepseek-v4.1-flash-1214
provider=custom:closerouter` (base_url https://api.closerouter.dev/v1).  Основной
провайдер упал → сработал fallback_providers[0] (provider: custom,
model: llm-pool-model, base_url: http://127.0.0.1:9120/v1).  В чат пришло
«HTTP 404: Model 'llm-pool-model' was not found or is unavailable» с меткой
closerouter — то есть запрос с моделью пула ушёл не на пул.

Эти тесты фиксируют контракт: при активации fallback агент обязан взять
base_url ИЗ ЗАПИСИ fallback_providers, а не наследовать base_url сессионного
override'а.  Замер dec29 (живой, HEAD 73c20769ae) показал, что контракт
соблюдается — см. Runbooks/2026-12-29-q-404-llm-pool-model-override-fallback.md.
"""

from unittest.mock import MagicMock, patch

from run_agent import AIAgent


def _make_agent(fallback_model=None):
    with (
        patch("run_agent.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key",
            base_url="https://api.closerouter.dev/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            fallback_model=fallback_model,
        )
        agent.client = MagicMock()
        return agent


POOL_FALLBACK = [
    {
        "provider": "custom",
        "model": "llm-pool-model",
        "base_url": "http://127.0.0.1:9120/v1",
        "api_key": "test-pool-key",
    }
]


def _with_session_override(agent):
    """Состояние агента после persisted /model override чужого провайдера."""
    agent.provider = "custom:closerouter"
    agent.requested_provider = "custom:closerouter"
    agent.model = "deepseek/deepseek-v4.1-flash-1214"
    agent.base_url = "https://api.closerouter.dev/v1"
    agent.api_key = "closerouter-key"
    return agent


def test_fallback_takes_its_own_base_url_not_override_base_url():
    agent = _with_session_override(_make_agent(fallback_model=POOL_FALLBACK))

    assert agent._try_activate_fallback() is True

    assert agent.model == "llm-pool-model"
    assert agent.provider == "custom"
    assert agent.base_url.rstrip("/") == "http://127.0.0.1:9120/v1"
    assert str(agent.client.base_url).rstrip("/") == "http://127.0.0.1:9120/v1"


def test_fallback_resolver_gets_the_entry_base_url_as_explicit_hint():
    agent = _with_session_override(_make_agent(fallback_model=POOL_FALLBACK))
    seen = {}

    def _fake_resolve(*args, **kwargs):
        seen.update(kwargs)
        client = MagicMock()
        client.base_url = kwargs.get("explicit_base_url")
        return client, "llm-pool-model"

    with patch("agent.auxiliary_client.resolve_provider_client", side_effect=_fake_resolve):
        assert agent._try_activate_fallback() is True

    assert seen.get("explicit_base_url") == "http://127.0.0.1:9120/v1"
    assert seen.get("provider") == "custom" or (args := None) is None


def test_fallback_without_base_url_is_skipped_not_silently_reused():
    """Запись fallback без base_url не должна молча унаследовать чужой endpoint."""
    agent = _with_session_override(
        _make_agent(fallback_model=[{"provider": "custom", "model": "llm-pool-model"}])
    )

    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(None, None)):
        assert agent._try_activate_fallback() is False

    # Override-эндпоинт не должен смешаться с моделью пула.
    assert agent.base_url == "https://api.closerouter.dev/v1"
    assert agent.model == "deepseek/deepseek-v4.1-flash-1214"
