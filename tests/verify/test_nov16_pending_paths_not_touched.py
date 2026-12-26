"""nov16: «тронут» ≠ «в работе» — откат к HEAD обязан снимать pending.

Метка была похожа на проверку факта касания: файл правили и откатили
(`git checkout`), содержимое снова байт-в-байт как в HEAD, а путь оставался в
`changed_paths` и продолжал выглядеть как незакрытая работа.

Вердикт и раньше считался по содержимому (`_path_matches_head`), но наружу
отдавался только общий список тронутых путей — по нему нельзя отличить
откаченный файл от реально pending. Теперь есть `pending_paths`.

Тест идёт через `verification_status` с реальной временной БД, как nov15:
юнит-тесты помощника проходят и при сломанной логике вердикта.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent.verification_evidence import (
    mark_workspace_edited,
    record_verify_run,
    verification_status,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes-home"))
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    return tmp_path


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text(json.dumps({"name": "p"}), encoding="utf-8")
    (project / "work.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "t")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "base")
    return project


def test_reverted_edit_is_not_pending(hermes_home):
    """Правка откачена к HEAD: verdict passed, pending пуст, след сохранён."""
    project = _project(hermes_home)
    target = project / "work.py"

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    target.write_text("VALUE = 2\n", encoding="utf-8")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(target)])
    assert verification_status(session_id="s1", cwd=project)["status"] == "stale"

    _git(project, "checkout", "--", "work.py")
    status = verification_status(session_id="s1", cwd=project)

    assert status["status"] == "passed", status
    assert status["pending_paths"] == [], status
    assert str(target) in status["changed_paths"], status


def test_pending_edit_is_reported_as_pending(hermes_home):
    """Негативный контроль: неоткаченная правка обязана быть в pending."""
    project = _project(hermes_home)
    target = project / "work.py"

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    target.write_text("VALUE = 99\n", encoding="utf-8")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(target)])
    status = verification_status(session_id="s1", cwd=project)

    assert status["status"] == "stale", status
    assert status["pending_paths"] == [str(target)], status


def test_pending_paths_exposed_before_any_evidence(hermes_home):
    """Без доказательства статус unverified, но pending всё равно виден."""
    project = _project(hermes_home)
    target = project / "work.py"

    target.write_text("VALUE = 5\n", encoding="utf-8")
    mark_workspace_edited(session_id="s9", cwd=project, paths=[str(target)])
    status = verification_status(session_id="s9", cwd=project)

    assert status["status"] == "unverified", status
    assert status["pending_paths"] == [str(target)], status
