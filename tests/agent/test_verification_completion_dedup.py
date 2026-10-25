"""Regression for Sep20: real successful checks must settle unchanged edits."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import looks_like_codex_intermediate_ack
from agent.verification_evidence import (
    classify_verification_command, mark_workspace_edited,
    record_terminal_result, verification_status,
)
from agent.verification_stop import build_verify_on_stop_nudge


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (root / "app.py").write_text("VALUE = 1\n")
    (root / "test_app.py").write_text("from app import VALUE\ndef test_value():\n    assert VALUE == 1\n")
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / "app.py")])
    return root


@pytest.mark.parametrize("executable", ["/opt/venv/bin/python", "/opt/venv/bin/python3", "/opt/venv/bin/python3.12", "./venv/bin/python", "/opt/venv/bin/pytest"])
def test_absolute_verifier_with_xdist_and_absolute_target(workspace, executable):
    module = "" if executable.endswith("pytest") else " -m pytest"
    evidence = classify_verification_command(
        f"{executable}{module} -n0 -q {workspace}/test_app.py",
        cwd=workspace, session_id="s", exit_code=0,
    )
    assert evidence is not None
    assert (evidence.status, evidence.scope) == ("passed", "targeted")


@pytest.mark.parametrize("suffix", [" || true", " ; true", " &"])
def test_masked_absolute_verifier_still_rejected(workspace, suffix):
    """Operators that genuinely keep the status from proving the test.

    oct25: `` | tee log`` was dropped from this list when commit 6c0d94ae38 made
    a real pipe recordable on the strength of the runner's own summary (the
    pipeline status belongs to ``tee``). A pipe with a FAILING summary is still
    rejected — see tests/agent/test_verification_pipe_tail_oct24.py and
    /root/.hermes/scripts/tests/test_verification_masked_command_oct25.py.
    """
    assert record_terminal_result(command=f"{sys.executable} -m pytest -n0 -q{suffix}",
        cwd=workspace, session_id="s", exit_code=0, output="1 passed") is None
    assert verification_status(session_id="s", cwd=workspace)["status"] == "unverified"


def test_real_terminal_exit_and_content_versions_settle_stop(workspace):
    command = f"{sys.executable} -m pytest -n0 -q {workspace}/test_app.py"
    result = subprocess.run(command, shell=True, cwd=workspace, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert record_terminal_result(command=command, cwd=workspace, session_id="s",
        exit_code=result.returncode, output=result.stdout) is not None
    paths = [str(workspace / "app.py")]
    for _ in range(3):
        assert build_verify_on_stop_nudge(session_id="s", changed_paths=paths) is None
    # An out-of-band edit must invalidate even without a file-tool notification.
    (workspace / "app.py").write_text("VALUE = 2\n")
    assert verification_status(session_id="s", cwd=workspace)["status"] == "stale"
    assert build_verify_on_stop_nudge(session_id="s", changed_paths=paths) is not None


def test_rerun_preserves_version_binding_and_edit_hook_invalidates(workspace):
    for _ in range(2):
        record_terminal_result(command="pytest", cwd=workspace, session_id="s", exit_code=0)
    (workspace / "app.py").write_text("VALUE = 3\n")
    assert verification_status(session_id="s", cwd=workspace)["status"] == "stale"
    record_terminal_result(command="pytest", cwd=workspace, session_id="s", exit_code=0)
    assert verification_status(session_id="s", cwd=workspace)["status"] == "passed"
    mark_workspace_edited(session_id="s", cwd=workspace, paths=[str(workspace / "new.py")])
    assert verification_status(session_id="s", cwd=workspace)["status"] == "stale"
    assert verification_status(session_id="other", cwd=workspace)["status"] == "unverified"


def test_nonzero_exit_cannot_be_overridden_by_passing_output(workspace):
    record_terminal_result(command=f"{sys.executable} -m pytest -n0 -q", cwd=workspace,
        session_id="s", exit_code=1, output="100 passed")
    assert verification_status(session_id="s", cwd=workspace)["status"] == "failed"


@pytest.mark.parametrize("text", [
    "Фоновая проверка обновления индексов завершилась: 22 профильных теста прошли. Эти изменения уже включены в сохранённый коммит и проверены общим прогоном — 703 теста прошли. Дополнительных исправлений не требуется.",
    "Завершилась и вторая фоновая проверка: 35 тестов watchdog и порядка обновления индексов прошли. Результат уже учтён в общей проверке и сохранённых исправлениях. Новых ошибок или оставшихся действий нет.",
])
def test_actual_completed_background_reports_are_not_future_intent(text):
    agent = SimpleNamespace(_strip_think_blocks=lambda s: s)
    assert not looks_like_codex_intermediate_ack(agent, "/root/project", text, [])


@pytest.mark.parametrize("text", ["Уже проверяю файлы.", "Сейчас проверю файлы.", "I'll run the tests."])
def test_real_unfinished_intent_still_nudges(text):
    agent = SimpleNamespace(_strip_think_blocks=lambda s: s)
    assert looks_like_codex_intermediate_ack(agent, "/root/project", text, [])
