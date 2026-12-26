"""nov15: a COMMITTED edit must not flip the verdict to 'stale'.

Measured defect: the verdict compared the session's last edit time with the
evidence timestamp and returned 'stale' on any later edit, even when that edit
was committed minutes ago and the working tree was clean for the path.

The important half of this file is the verdict-level test: the unit tests for
`_path_matches_head` keep passing even when the verdict logic is reverted to the
old unconditional 'stale'. That was proven by mutation, and it is why these
tests go through `verification_status` with a real temp DB.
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
    """A marker-rooted git workspace with one committed file."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text(json.dumps({"name": "p"}), encoding="utf-8")
    target = project / "work.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "t")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "base")
    return project


def test_committed_edit_keeps_passed(hermes_home):
    """Edit, commit, then mark edited: the verdict must stay 'passed'."""
    project = _project(hermes_home)
    target = project / "work.py"

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    target.write_text("VALUE = 2\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "change")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(target)])

    assert verification_status(session_id="s1", cwd=project)["status"] == "passed"


def test_uncommitted_edit_still_goes_stale(hermes_home):
    """The negative control: pending work must invalidate the evidence."""
    project = _project(hermes_home)
    target = project / "work.py"

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    target.write_text("VALUE = 99\n", encoding="utf-8")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(target)])

    assert verification_status(session_id="s1", cwd=project)["status"] == "stale"


def test_untracked_file_goes_stale(hermes_home):
    """A new file is never 'committed', so it must invalidate the evidence."""
    project = _project(hermes_home)
    fresh = project / "brand_new.py"

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    fresh.write_text("X = 1\n", encoding="utf-8")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(fresh)])

    assert verification_status(session_id="s1", cwd=project)["status"] == "stale"


def test_mixed_committed_and_pending_stays_stale(hermes_home):
    """One committed path does not rescue a sibling that is still pending."""
    project = _project(hermes_home)
    a = project / "work.py"
    b = project / "other.py"
    b.write_text("B = 1\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "add b")

    record_verify_run(root=project, session_id="s1", ok=True, output="green")

    a.write_text("VALUE = 3\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "commit a")
    b.write_text("B = 2\n", encoding="utf-8")  # left pending on purpose
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(a), str(b)])

    assert verification_status(session_id="s1", cwd=project)["status"] == "stale"


def test_non_repo_path_fails_closed(hermes_home, tmp_path):
    """No git repo means no proof: the verdict must not improve by accident."""
    project = _project(hermes_home)
    loose = tmp_path / "outside"
    loose.mkdir()
    target = loose / "loose.py"
    target.write_text("Y = 1\n", encoding="utf-8")

    record_verify_run(root=project, session_id="s1", ok=True, output="green")
    mark_workspace_edited(session_id="s1", cwd=project, paths=[str(target)])

    assert verification_status(session_id="s1", cwd=project)["status"] == "stale"
