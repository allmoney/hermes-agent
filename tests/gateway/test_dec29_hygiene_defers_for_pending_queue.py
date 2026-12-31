"""dec29: Session hygiene уступает очереди — не сжимает историю, пока ждёт сообщение.

Инцидент 28.12 07:47 UTC: ход стоял в ``initializing`` две минуты, пока
session-hygiene сжатие 331K-токенной истории «стримило» сводку. Если в очереди
сессии уже ждёт следующее сообщение, многоминутное сжатие до старта агента
откладывает ответ на него. Теперь hygiene откладывается, когда очередь непуста
(контекст всё равно дожмёт сам агент через preflight threshold 0.7), но
аварийный порог ``_HARD_MSG_LIMIT`` не откладывается никогда.
"""

import importlib
import sys
import types
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# DEC29_HYGIENE_DEFER_PENDING — маркер патча (см. check-bundled-patches.sh REGISTRY).

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from gateway.session import SessionEntry, SessionSource


def _make_history(n_messages: int, content_size: int = 400) -> list:
    history = []
    content = "x" * content_size
    for i in range(n_messages):
        role = "user" if i % 2 == 0 else "assistant"
        history.append({"role": role, "content": content, "timestamp": f"t{i}"})
    return history


class _CaptureAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="fake-token"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append({"chat_id": chat_id, "content": content})
        return SendResult(success=True, message_id="m1")

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


def _build_runner(monkeypatch, tmp_path, *, config_text: str, compress_cls):
    fake_dotenv = types.ModuleType("dotenv")
    fake_dotenv.load_dotenv = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)

    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = compress_cls
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(config_text)

    gateway_run = importlib.import_module("gateway.run")
    runner = object.__new__(gateway_run.GatewayRunner)
    adapter = _CaptureAdapter()
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="fake-token")}
    )
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = SessionEntry(
        session_key="agent:main:telegram:dm:12345",
        session_id="sess-hyg",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner.session_store.load_transcript.return_value = _make_history(6)
    runner.session_store.has_any_sessions.return_value = True
    runner.session_store.rewrite_transcript = MagicMock()
    runner.session_store.append_to_transcript = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._pending_approvals = {}
    runner._session_db = None
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._run_agent = AsyncMock(
        return_value={
            "final_response": "ok",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "last_prompt_tokens": 0,
        }
    )

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100,
    )
    event = MessageEvent(
        text="hello",
        source=SessionSource(
            platform=Platform.TELEGRAM,
            chat_id="12345",
            chat_type="dm",
            user_id="12345",
        ),
        message_id="1",
    )
    return gateway_run, runner, event


class _FastCompressAgent:
    last_instance = None

    def __init__(self, **kwargs):
        self.model = kwargs.get("model")
        self.session_id = kwargs.get("session_id", "fake-session")
        self._session_db = kwargs.get("session_db")
        self._last_compaction_in_place = False
        self.compression_in_place = False
        self.context_compressor = SimpleNamespace(
            bind_session_state=MagicMock(),
            _last_compress_aborted=False,
            _last_aux_model_failure_model=None,
        )
        self.shutdown_memory_provider = MagicMock()
        self.close = MagicMock()
        type(self).last_instance = self

    def _compress_context(self, messages, *_args, **_kwargs):
        return ([{"role": "assistant", "content": "summary"}], None)


CFG = "compression:\n  enabled: true\n  hygiene_timeout_seconds: 5\n"


@pytest.mark.asyncio
async def test_hygiene_deferred_when_pending_queue_item(monkeypatch, tmp_path, caplog):
    """Очередь непуста → hygiene не стартует, ход идёт к агенту сразу."""
    _FastCompressAgent.last_instance = None
    gateway_run, runner, event = _build_runner(
        monkeypatch, tmp_path, config_text=CFG, compress_cls=_FastCompressAgent
    )
    monkeypatch.setattr(runner, "_queue_depth", lambda *a, **k: 1, raising=False)
    monkeypatch.setattr(runner, "_durable_queue_depth", lambda *a, **k: 0, raising=False)

    with caplog.at_level("INFO"):
        result = await runner._handle_message(event)

    assert result == "ok"
    assert _FastCompressAgent.last_instance is None, "hygiene must not compress while queue is non-empty"
    assert runner._run_agent.await_count == 1
    assert any("Session hygiene: deferred" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_hygiene_runs_when_no_pending_queue(monkeypatch, tmp_path):
    """Очередь пуста → обычное поведение: hygiene сжимает до старта агента."""
    _FastCompressAgent.last_instance = None
    gateway_run, runner, event = _build_runner(
        monkeypatch, tmp_path, config_text=CFG, compress_cls=_FastCompressAgent
    )
    monkeypatch.setattr(runner, "_queue_depth", lambda *a, **k: 0, raising=False)
    monkeypatch.setattr(runner, "_durable_queue_depth", lambda *a, **k: 0, raising=False)

    result = await runner._handle_message(event)

    assert result == "ok"
    assert _FastCompressAgent.last_instance is not None, "hygiene must run when nothing is queued"


@pytest.mark.asyncio
async def test_runaway_hard_message_limit_is_never_deferred(monkeypatch, tmp_path):
    """Аварийный порог по числу сообщений не откладывается даже при очереди."""
    _FastCompressAgent.last_instance = None
    cfg = "compression:\n  enabled: true\n  hygiene_timeout_seconds: 5\n  hygiene_hard_message_limit: 4\n"
    gateway_run, runner, event = _build_runner(
        monkeypatch, tmp_path, config_text=cfg, compress_cls=_FastCompressAgent
    )
    monkeypatch.setattr(runner, "_queue_depth", lambda *a, **k: 1, raising=False)
    monkeypatch.setattr(runner, "_durable_queue_depth", lambda *a, **k: 0, raising=False)

    result = await runner._handle_message(event)

    assert result == "ok"
    assert _FastCompressAgent.last_instance is not None, (
        "the hard message-count safety valve must fire even with a non-empty queue"
    )
