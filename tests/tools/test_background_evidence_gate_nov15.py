"""Background runs must file verification evidence — and only clean ones.

NOV15: `record_terminal_result` lived in the foreground branch of
`terminal_tool.py` only, so a full suite (5-7 min, past the 420 s foreground
ceiling) could never become evidence. Filing happens on process completion
instead — but the naive version filed MUTATED runs too: a command like

    cp patch.py mod.py && pytest -q | tail -3

records `canonical=pytest status=passed` while the pass belongs to the whole
`&&` chain, and the last pipe stage is `tail`. Four such rows (5011, 5012,
5019, 5020) landed in the live DB before this gate existed.

The gate must be conservative in both directions: a plain pytest run counts
even with `cd … &&` or a `> log; echo RC=$?` reporter, while any mutating verb
or pipe disqualifies the run.
"""

import pytest

from tools.process_registry import _is_pure_verification

PURE = [
    "pytest tests/ -q",
    "cd /root/.hermes/scripts && pytest tests/ -q",
    "cd /root/.hermes/scripts && pytest tests/ -q -k 'evidence or verify'",
    '(cd /root/.hermes/scripts && pytest tests/ -q > /tmp/x.log 2>&1; echo "RC=$?" >> /tmp/x.log)',
    "hermes verify --json",
    "npm run check",
]

MUTATING = [
    # The incident: mutation above the test in one && chain.
    "cd /tmp && cp /tmp/ve_after.py /usr/local/lib/hermes-agent/agent/x.py && pytest tests/ -q",
    "cd /tmp && python3 - <<'EOF' && pytest",
    "sed -i 's/a/b/' mod.py && pytest",
    "patch -p1 < fix.diff && pytest",
    "git checkout -- . && pytest",
    # A pipe's status belongs to its last stage, never to pytest.
    "pytest tests/ -q | tail -3",
    "pytest tests/ -q 2>&1 | tee /tmp/x.log",
    # Non-commands.
    "",
]


@pytest.mark.parametrize("command", PURE)
def test_clean_runs_count_as_evidence(command):
    assert _is_pure_verification(command) is True


@pytest.mark.parametrize("command", MUTATING)
def test_mutating_or_piped_runs_never_count(command):
    assert _is_pure_verification(command) is False


def test_in_place_mutation_above_test_is_rejected():
    """Regression for rows 5011/5012/5019/5020 in the live evidence DB."""
    incident = (
        "cd /tmp && cp /tmp/ve_after_nov15.py "
        "/usr/local/lib/hermes-agent/agent/verification_evidence.py && "
        "python3 - <<'EOF'\n"
        "open(p,'w').write(t.replace(old, mut, 1))\n"
        "EOF\n"
        "cd /root/.hermes/scripts && pytest tests/ -q -k evidence | tail -3"
    )
    assert _is_pure_verification(incident) is False
