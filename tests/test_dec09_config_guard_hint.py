"""dec09: the Hermes-config write guard must not recommend the action it refuses.

The old message said:

    Agent cannot modify security-sensitive configuration.
    Edit ~/.hermes/config.yaml directly or use 'hermes config' instead.

"Edit directly" is precisely what the guard just blocked, so a model reads it
as permission and retries with another file tool, fails again, and then
describes the edit as done — which is what the file-mutation verifier footer
had to correct in front of the user. The message now names a mechanism that
actually works (`hermes config set`) and requires a read-back.
"""
import os
from pathlib import Path

import pytest

from tools import file_tools


def _cfg_path() -> str:
    return str(file_tools._get_hermes_config_resolved())


def test_guard_still_refuses_hermes_config():
    msg = file_tools._check_sensitive_path(_cfg_path())
    assert msg, "guard must still refuse the Hermes config path"


def test_guard_message_does_not_recommend_blocked_action():
    msg = file_tools._check_sensitive_path(_cfg_path()) or ""
    assert "Edit ~/.hermes/config.yaml directly" not in msg
    assert "directly" not in msg.lower() or "hermes config set" in msg


def test_guard_message_names_working_mechanism():
    msg = file_tools._check_sensitive_path(_cfg_path()) or ""
    assert "hermes config set" in msg, "must name the supported CLI path"
    assert "read" in msg.lower(), "must require a read-back before claiming success"


def test_guard_marker_present():
    src = Path(file_tools.__file__).read_text(encoding="utf-8")
    assert "DEC09_CONFIG_GUARD_ACTIONABLE_HINT" in src
