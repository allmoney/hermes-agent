"""Hermetic acceptance cases for the Python/data lifecycle-guard boundary.

Commands and dangerous fixture contents are ONLY passed to the scanner; none
are executed. These cases pin the interpreter-aware boundary: Python data
reads are exempt, anything that can execute a reference stays blocked. A
suffix/read_text exemption is NOT used — the same file can be executed later,
so the decision is made from the execution semantics of the Python source.
"""

import shlex

import pytest

from cron.lifecycle_guard import (
    _direct_lifecycle_scan,
    contains_gateway_lifecycle_command_or_referenced_script as scan,
)


def heredoc(body):
    return "python3 <<'PYCODE'\n" + body + "\nPYCODE"


@pytest.mark.parametrize("reader", [
    "cfg = yaml.safe_load(Path({path}).read_text())\nprint(cfg.keys())",
    "manifest = json.loads(Path({path}).read_text())\nprint(manifest.keys())",
])
def test_read_only_python_data_is_not_a_referenced_script(tmp_path, reader):
    """A read-only data load must not be refused (live false positive, sep21).

    Regression: shlex punctuation split `Path(<literal>).read_text()` into a
    segment whose executable token was the data path, so the guard read the
    data file and matched lifecycle-shaped text inside it.
    """
    data = tmp_path / "config.yaml"
    # JSON is valid safe YAML too. No real configuration or credentials read.
    data.write_text('{"note": "hermes gateway restart"}\n')
    command = heredoc(
        "from pathlib import Path\nimport yaml, json\n"
        + reader.format(path=repr(str(data)))
    )
    assert _direct_lifecycle_scan(command) is False
    assert scan(command) is False


@pytest.mark.parametrize("body", [
    "exec(Path({path}).read_text())",
    "text = Path({path}).read_text()\nexec(text)",
    "text = Path({path}).read_text()\nrunner = exec\nrunner(text)",
    "import runpy\nrunpy.run_path({path})",
    "from importlib.machinery import SourceFileLoader\n"
    "SourceFileLoader('helper', str(Path({path}))).load_module()",
])
def test_executable_python_reference_must_remain_blocked(tmp_path, body):
    # Extension cannot distinguish data from executable source.
    script = tmp_path / "config.yaml"
    script.write_text('import os\nos.system("hermes gateway restart")\n')
    command = heredoc("from pathlib import Path\n" + body.format(path=repr(str(script))))
    assert scan(command) is True


@pytest.mark.parametrize("wrapper", [
    "bash {path}",
    "source {path}",
    "sh -c {payload}",
    "{path}",
])
def test_shell_execution_of_data_suffix_must_remain_blocked(tmp_path, wrapper):
    script = tmp_path / "config.yaml"
    script.write_text("hermes gateway restart\n")
    command = wrapper.format(path=shlex.quote(str(script)), payload=shlex.quote(f"bash {script}"))
    assert scan(command) is True


@pytest.mark.parametrize("command", [
    "python3 {path}",
    "env python3 {path}",
    "sh -c {payload}",
])
def test_python_interpreter_and_wrapper_execution_is_blocked(tmp_path, command):
    """A Python script operand is executable source, not data."""
    script = tmp_path / "config.yaml"
    script.write_text('import os\nos.system("hermes gateway restart")\n')
    assert scan(command.format(path=shlex.quote(str(script)), payload=shlex.quote(f"python3 {script}"))) is True


def test_python_import_loader_execution_is_blocked(tmp_path):
    """The positional file argument of an import loader is executable source."""
    script = tmp_path / "config.yaml"
    script.write_text('import os\nos.system("hermes gateway restart")\n')
    command = heredoc(
        "from importlib.machinery import SourceFileLoader\n"
        f"SourceFileLoader('helper', {str(script)!r}).load_module()"
    )
    assert scan(command) is True


def test_python_literal_command_is_blocked(tmp_path):
    """A lifecycle command written in Python source is still caught."""
    command = heredoc("import os\nos.system('hermes gateway restart')")
    assert scan(command) is True


def test_unknown_python_consumer_fails_closed(tmp_path):
    """Execution-capable source keeps the fail-closed read of its references."""
    script = tmp_path / "config.yaml"
    script.write_text("hermes gateway restart\n")
    command = heredoc(
        "from pathlib import Path\nimport yaml, os\n"
        f"cfg = yaml.safe_load(Path({str(script)!r}).read_text())\n"
        "runner = getattr(os, 'system')\n"
    )
    assert scan(command) is True


def test_multiline_prose_in_referenced_data_does_not_match(tmp_path):
    """Prose split across lines is not a shell invocation."""
    script = tmp_path / "notes.yaml"
    script.write_text("notes:\n  hermes\n  gateway restart\n")
    assert scan(f"bash {shlex.quote(str(script))}") is False


def test_backslash_continuation_still_matches(tmp_path):
    """A real invocation split with a line continuation stays blocked."""
    assert scan("hermes gateway \\\n  restart") is True


def test_shell_heredoc_bodies_are_still_walked(tmp_path):
    """Only Python heredocs are exempt from the shell walk."""
    script = tmp_path / "helper.sh"
    script.write_text("hermes gateway restart\n")
    command = "sh <<'EOF'\nbash " + str(script) + "\nEOF"
    assert scan(command) is True


# --- argv-list spawn form (sep21 gap, closed) -----------------------------
# The per-literal payload walk saw only 'hermes', 'gateway', 'restart'
# separately, so an argv list never matched. The joined form is now checked.
@pytest.mark.parametrize("call", [
    "subprocess.run([{argv}])",
    "subprocess.run([{argv}], check=True)",
    "subprocess.Popen([{argv}])",
    "subprocess.check_output([{argv}])",
])
def test_argv_list_lifecycle_spawn_is_blocked(call):
    argv = ", ".join(repr(part) for part in ("hermes", "gateway", "restart"))
    command = heredoc("import subprocess\n" + call.format(argv=argv))
    assert scan(command) is True


def test_non_lifecycle_argv_list_is_not_blocked():
    """No over-blocking: a spawn call that is not a lifecycle action passes."""
    command = heredoc("import subprocess\nsubprocess.run(['ls', '-la', '/tmp'])")
    assert scan(command) is False


def test_argv_list_split_across_quotes_is_blocked():
    """Adjacent literals of one argv entry still join into the command."""
    command = heredoc(
        "import subprocess\n"
        "subprocess.run(['hermes', 'gateway', 'res' + 'tart'])"
    )
    assert scan(command) is True
