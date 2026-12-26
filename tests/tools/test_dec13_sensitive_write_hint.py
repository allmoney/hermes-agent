"""HANDOFF_PATCH_DEC13_SENSITIVE_WRITE_HINT: refusal says NOTHING was written.

Refusal text must explicitly forbid reporting the file as changed, so a
turn cannot summarise an /etc drop-in as done after write_file refused.
"""
from __future__ import annotations

from tools.file_tools import _check_sensitive_path


def test_system_path_refusal_says_nothing_written():
    err = _check_sensitive_path("/etc/systemd/system/demo.service.d/zz-x.conf")
    assert err is not None
    assert "NOTHING was written" in err
    assert "do not report this file" in err


def test_tmp_path_is_allowed():
    assert _check_sensitive_path("/root/tmp/demo.conf") is None


def test_boot_refusal_also_explicit():
    err = _check_sensitive_path("/boot/grub/grub.cfg")
    assert err is not None and "NOTHING was written" in err
