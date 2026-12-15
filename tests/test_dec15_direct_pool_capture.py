"""DEC15_DIRECT_POOL_CAPTURE regression tests.

Cron and delegated-child turns run inline via ``direct_api_call`` (see
``should_use_direct_api_call``), which historically skipped the X-Pool-*
header capture that ``interruptible_api_call`` performs on success. The
cron footer therefore always rendered the configured pool alias
(``llm-pool-model``) instead of the actual upstream model/base.

These tests drive the capture logic through the real
``direct_api_call`` with a stubbed dispatch that mimics the pool's
``with_raw_response`` header stash (``agent._pool_raw_headers``) and a
body-model fallback, verifying the attributes land on the agent.
"""

from types import SimpleNamespace

import pytest

import agent.chat_completion_helpers as cch


class _FakeAgent:
    platform = "cron"
    api_mode = "chat_completions"
    provider = "custom:llm-pool"
    base_url = "http://127.0.0.1:9120/v1"

    def __init__(self):
        self._interrupt_requested = False

    def _compute_non_stream_stale_timeout(self, api_kwargs):
        return float("inf")

    def _resolve_request_client_timeout(self, api_kwargs, stale_timeout):
        return None

    def _create_request_openai_client(self, reason=None, api_kwargs=None):
        return SimpleNamespace(close=lambda: None)

    def _close_request_openai_client(self, client, reason=None):
        pass

    def _touch_activity(self, msg):
        pass


def _run_direct(monkeypatch, agent, response):
    def fake_dispatch(ag, api_kwargs, *, make_client):
        # Mirror _dispatch_nonstreaming_api_request's pool branch: raw
        # headers stashed on the agent before returning the parsed body.
        hdrs = getattr(response, "_hdrs", None)
        if hdrs is not None:
            ag._pool_raw_headers = hdrs
        return response

    monkeypatch.setattr(cch, "_dispatch_nonstreaming_api_request", fake_dispatch)
    monkeypatch.setattr(cch, "_reset_stale_streak", lambda ag: None)
    return cch.direct_api_call(agent, {"model": "llm-pool-model"})


def test_direct_captures_pool_headers(monkeypatch):
    agent = _FakeAgent()
    resp = SimpleNamespace(
        model="llm-pool-model",
        _hdrs={
            "x-pool-model": "gpt-5.4-mini",
            "x-pool-base-url": "https://api.openai.com/v1",
            "x-pool-key-id": "991378",
        },
    )
    out = _run_direct(monkeypatch, agent, resp)
    assert out is resp
    assert agent._pool_model == "gpt-5.4-mini"
    assert agent._pool_base_url == "https://api.openai.com/v1"
    assert agent._pool_key_id == "991378"


def test_direct_body_model_fallback(monkeypatch):
    agent = _FakeAgent()
    resp = SimpleNamespace(model="claude-sonnet-4.5", _hdrs=None)
    _run_direct(monkeypatch, agent, resp)
    assert agent._pool_model == "claude-sonnet-4.5"
    assert not hasattr(agent, "_pool_base_url")


def test_direct_alias_body_model_not_captured(monkeypatch):
    agent = _FakeAgent()
    resp = SimpleNamespace(model="llm-pool-model", _hdrs=None)
    _run_direct(monkeypatch, agent, resp)
    assert not hasattr(agent, "_pool_model")


def test_direct_header_wins_over_body(monkeypatch):
    agent = _FakeAgent()
    resp = SimpleNamespace(
        model="body-model-x",
        _hdrs={"x-pool-model": "header-model-y"},
    )
    _run_direct(monkeypatch, agent, resp)
    assert agent._pool_model == "header-model-y"
