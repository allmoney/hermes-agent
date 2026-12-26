"""Deferred prompt при занятой сессии (nov25).

Проверяем свойства, а не факт вызова:
- причина отказа lease различима (aborted vs timeout vs acquired);
- ввод сохраняется на диск и переживает ход/процесс;
- повторное чтение не даёт дубль;
- сессии изолированы;
- битая строка не блокирует остальные.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import hermes_state  # noqa: E402
import run_agent  # noqa: E402


class _Stub:
    def __init__(self, acquired):
        self.acquired = acquired

    def try_acquire_session_turn_lease(self, *a, **k):
        return self.acquired


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(run_agent, "get_hermes_home", lambda: tmp_path)
    return tmp_path


# ---- reason_out -----------------------------------------------------------

def test_reason_aborted_when_should_abort():
    reason = {}
    ok = hermes_state.SessionDB.acquire_session_turn_lease(
        _Stub(False), "s1", "h1", wait_seconds=5.0,
        should_abort=lambda: True, reason_out=reason,
    )
    assert ok is False and reason["reason"] == "aborted"


def test_reason_timeout_when_budget_exhausted():
    reason = {}
    ok = hermes_state.SessionDB.acquire_session_turn_lease(
        _Stub(False), "s1", "h1", wait_seconds=0.0, reason_out=reason,
    )
    assert ok is False and reason["reason"] == "timeout"


def test_reason_acquired_on_success():
    reason = {}
    ok = hermes_state.SessionDB.acquire_session_turn_lease(
        _Stub(True), "s1", "h1", wait_seconds=0.0, reason_out=reason,
    )
    assert ok is True and reason["reason"] == "acquired"


def test_reason_out_is_optional():
    ok = hermes_state.SessionDB.acquire_session_turn_lease(
        _Stub(True), "s1", "h1", wait_seconds=0.0,
    )
    assert ok is True


# ---- durable stash --------------------------------------------------------

def test_stash_and_take_roundtrip(home):
    key = run_agent._stash_deferred_prompt("sess-1", "не потеряй меня")
    assert key
    path = run_agent._deferred_prompt_path("sess-1")
    assert path.exists()
    assert run_agent._take_deferred_prompts("sess-1") == ["не потеряй меня"]
    assert not path.exists()


def test_take_is_not_repeating(home):
    run_agent._stash_deferred_prompt("sess-1", "один раз")
    assert run_agent._take_deferred_prompts("sess-1") == ["один раз"]
    assert run_agent._take_deferred_prompts("sess-1") == []


def test_sessions_are_isolated(home):
    run_agent._stash_deferred_prompt("sess-a", "для A")
    run_agent._stash_deferred_prompt("sess-b", "для B")
    assert run_agent._take_deferred_prompts("sess-a") == ["для A"]
    assert run_agent._take_deferred_prompts("sess-b") == ["для B"]


def test_broken_line_does_not_block_others(home):
    path = run_agent._deferred_prompt_path("sess-x")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"text": "живой"}, ensure_ascii=False) + "\n{битый json\n",
        encoding="utf-8",
    )
    assert run_agent._take_deferred_prompts("sess-x") == ["живой"]


def test_empty_text_is_not_stashed(home):
    assert run_agent._stash_deferred_prompt("sess-1", "   ") is None
    assert run_agent._take_deferred_prompts("sess-1") == []


def test_session_id_is_path_safe(home):
    run_agent._stash_deferred_prompt("../evil/../../x", "payload")
    files = list((home / "state" / "deferred-prompts").glob("*.jsonl"))
    assert len(files) == 1
    assert files[0].parent == home / "state" / "deferred-prompts"
    assert ".." not in files[0].name
