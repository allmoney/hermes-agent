"""Coding verification evidence ledger.

This module records what the agent actually proved while working in a code
workspace. It is deliberately passive: it never decides to run a suite, never
blocks completion, and never upgrades targeted checks into "repo green".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_constants import get_hermes_home


_DB_LOCK = threading.Lock()
_MAX_OUTPUT_SUMMARY_CHARS = 2000
_MAX_EVIDENCE_AGE_DAYS = 30
_MAX_EVENTS_PER_SESSION_ROOT = 100
_MAX_TOTAL_UNREFERENCED_EVENTS = 10_000
_AD_HOC_SCRIPT_NAME_PREFIXES = ("hermes-verify-", "hermes-ad-hoc-")
_VERIFY_SCHEMA_VERSION = 2  # HANDOFF_PATCH_SEP20_VERIFICATION_VERSIONS


@dataclass(frozen=True)
class _ShellSegment:
    tokens: list[str]
    following_operator: str | None = None


@dataclass(frozen=True)
class VerificationEvidence:
    """A classified command result worth recording."""

    command: str
    canonical_command: str
    kind: str
    scope: str
    status: str
    exit_code: int
    cwd: str
    root: str
    session_id: str
    output_summary: str = ""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _retention_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=_MAX_EVIDENCE_AGE_DAYS)).isoformat()


def _db_path() -> Path:
    return get_hermes_home() / "verification_evidence.db"


def _connect() -> sqlite3.Connection:
    from hermes_state import apply_wal_with_fallback

    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        apply_wal_with_fallback(conn, db_label="verification_evidence.db")
        conn.execute("PRAGMA busy_timeout=5000")
        _ensure_schema(conn)
    except Exception:
        # A PRAGMA/DDL failure after a successful connect() must not leak the
        # just-opened connection back to the caller.
        conn.close()
        raise
    return conn


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    """Open a connection, commit/rollback on exit, and ALWAYS close it.

    ``sqlite3.Connection.__enter__``/``__exit__`` only commit or roll back the
    transaction; they do not close the connection. Using ``with _connect()``
    alone therefore leaks a connection — and its WAL/SHM file descriptors — on
    every call, deferring the close to the garbage collector, which over a
    long-running process can exhaust ``RLIMIT_NOFILE`` (the cron-ledger sibling
    of this bug was #69567 / PR #69594).
    """
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS verification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            session_id TEXT NOT NULL,
            cwd TEXT NOT NULL,
            root TEXT NOT NULL,
            command TEXT NOT NULL,
            canonical_command TEXT NOT NULL,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            status TEXT NOT NULL,
            exit_code INTEGER NOT NULL,
            output_summary TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS verification_state (
            session_id TEXT NOT NULL,
            root TEXT NOT NULL,
            last_event_id INTEGER,
            last_edit_at TEXT,
            changed_paths_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (session_id, root)
        )
        """
    )
    # Additive migration: old evidence has no file-version binding and must
    # be rechecked before it can suppress the completion guard.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(verification_state)")}
    if "verified_paths_json" not in columns:
        conn.execute("ALTER TABLE verification_state ADD COLUMN verified_paths_json TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_verification_events_session_root
        ON verification_events(session_id, root, id DESC)
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(_VERIFY_SCHEMA_VERSION),),
    )
    conn.commit()


def _split_shell_segments(command: str, *, posix: bool = True) -> list[_ShellSegment]:
    """Tokenize top-level shell commands while preserving their control operators."""
    raw_segments: list[tuple[str, str | None]] = []
    start = 0
    quote: str | None = None
    escaped = False
    index = 0

    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            escaped = True
            index += 1
            continue
        if quote:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue

        operator = None
        if command.startswith(("&&", "||", "|&"), index):
            operator = command[index:index + 2]
        elif char == "\n":
            operator = ";"
        elif char in ";|":
            operator = char
        elif (
            char == "&"
            and (index == 0 or command[index - 1] not in "<>")
            and not command.startswith(("&>", "&>>"), index)
        ):
            operator = char

        if operator is None:
            index += 1
            continue

        raw = command[start:index].strip()
        if not raw:
            return []
        raw_segments.append((raw, operator))
        index += 1 if char == "\n" else len(operator)
        start = index

    if quote or escaped:
        return []
    trailing = command[start:].strip()
    if trailing:
        raw_segments.append((trailing, None))
    elif raw_segments and raw_segments[-1][1] not in {";"}:
        return []

    segments: list[_ShellSegment] = []
    for raw, operator in raw_segments:
        try:
            tokens = shlex.split(raw, posix=posix)
        except ValueError:
            return []
        if not tokens:
            return []
        segments.append(_ShellSegment(tokens=tokens, following_operator=operator))
    return segments


def _exit_status_is_attributable(
    segments: list[_ShellSegment],
    match_index: int,
    exit_code: int,
    output_proves_status: bool = False,
) -> bool:
    """Whether the shell's status proves the matched segment's own status."""
    if not segments or not 0 <= match_index < len(segments):
        return False
    if any(segment.following_operator == "&" for segment in segments):
        return False

    # Strip trailing echo/printf REPORTERS before computing the sequence. Shape:
    # `pytest -q > log 2>&1; echo "RC=$?"`. This cannot mask a failure — `$?` is
    # expanded before the echo runs, and the operator is `;`, not `||`/`|`. Only
    # a pure suffix counts; `pytest; echo x; ls` still hits the plain rule.
    work = list(segments)
    if len(work) > 1:
        tail_start = len(work)
        while tail_start > 1 and work[tail_start - 1].tokens and work[
            tail_start - 1
        ].tokens[0] in {"echo", "printf"}:
            tail_start -= 1
        if tail_start < len(work) and all(
            work[i].following_operator == ";" for i in range(tail_start - 1, len(work) - 1)
        ):
            # A trailing reporter only reports `$?` — the status of the command
            # right before it. That is evidence ONLY for a single, unpiped
            # command: `pytest | tail; echo rc` reports tail's status, not the
            # suite's. So refuse when the work run itself ends in a pipe.
            work_before = work[:tail_start]
            if len(work_before) == 1 or not any(
                seg.following_operator in {"|", "||", "&"} for seg in work_before[:-1]
            ):
                work = work_before
                # The reporter carries `$?`, so `&&`-chaining rules do not apply
                # to it — but a non-zero status is still not a pass.
                if int(exit_code) != 0:
                    return False

    sequence_start = 0
    for index, segment in enumerate(work[:-1]):
        if segment.following_operator == ";":
            sequence_start = index + 1
    if match_index >= len(work) or match_index < sequence_start:
        return False
    segments = work

    sequence = segments[sequence_start:]
    operators = [segment.following_operator for segment in sequence[:-1]]
    if any(operator in {"||", "|"} for operator in operators):
        # MODEB_PIPE_TAIL_EVIDENCE_OCT24: a pipeline's exit status belongs to
        # its LAST command, so `pytest | tail` alone proves nothing about the
        # test. The CALLER may pass a stronger, independent proof — the parsed
        # output — via ``output_proves_status``.
        #
        # oct25: that override must apply to real pipes ONLY. For ``||`` the
        # status belongs to an *alternative command* ('pytest || true'), which
        # the output summary can never compensate for — allowing it re-opened
        # the masking hole (a failing run whose output still ends in
        # "1 passed" being filed as proof). Masking an exit status is a
        # deliberate operator decision, so only a genuine ``|`` qualifies.
        if any(operator == "||" for operator in operators):
            return False
        return bool(output_proves_status)
    if len(sequence) == 1:
        return True
    return int(exit_code) == 0 and all(operator == "&&" for operator in operators)


def _clean_token(token: str) -> str:
    token = token.strip()
    while token.startswith("./"):
        token = token[2:]
    return token


def _canonical_tokens(canonical: str) -> list[str]:
    try:
        return [_clean_token(t) for t in shlex.split(canonical) if t]
    except ValueError:
        return []


def _find_subsequence(tokens: list[str], needle: list[str]) -> Optional[int]:
    if not tokens or not needle or len(needle) > len(tokens):
        return None
    cleaned = [_clean_token(t) for t in tokens]
    for idx in range(0, len(cleaned) - len(needle) + 1):
        if cleaned[idx:idx + len(needle)] == needle:
            return idx
    return None


def _strip_command_prefix(tokens: list[str]) -> list[str]:
    """Remove harmless command prefixes before matching canonical commands."""
    remaining = list(tokens)
    if remaining and remaining[0] == "env":
        remaining = remaining[1:]
    while remaining and "=" in remaining[0] and not remaining[0].startswith("-"):
        remaining = remaining[1:]
    while remaining and remaining[0] in {"command", "time", "noglob"}:
        remaining = remaining[1:]
    return _strip_shell_redirections(remaining)


def _strip_shell_redirections(tokens: list[str]) -> list[str]:
    """Drop redirection operators and their targets from a segment's tokens.

    nov15: `pytest -q > /tmp/run.log 2>&1` did not classify as verification,
    because the redirect stayed in the token list (`['pytest','-q','>',path]`)
    and the needle `['pytest']` prefix-matched fine but `trailing_args` carried
    the redirect — and for `git archive ... ; echo rc` the *following* segment
    broke attribution. The practical effect was perverse: the honest way to run
    a suite (capture the log, read the real rc from a file) was the one shape
    that could never become evidence, so a demonstrably green tree kept asking
    to be proven again. Strip redirects, keep everything else.

    Handles `>`, `>>`, `<`, `2>`, `2>>`, `&>`, `&>>`, and the fused forms
    (`>/path`, `2>&1`, `&>file`) that bash accepts without a space.
    """
    if not tokens:
        return tokens
    out: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        # Pure operator: the target is the following token.
        if token in {">", ">>", "<", "<<", "2>", "2>>", "&>", "&>>", "1>", "1>>"}:
            skip_next = True
            continue
        # Fused redirect WITH a file target: `>/tmp/x`, `>>log`, `2>/dev/null`.
        # A bare fd-dup (`2>&1`, `1>&2`) is KEPT: dropping it made
        # `pytest -q 2>&1 | tail -3` look unpiped, which would let a pipe tail
        # prove a pass on the shell's rc — re-opening the oct24 masking hole.
        if re.match(r"^\d?>>?[^&]", token):
            continue
        out.append(token)
    return out


def _equivalent_needles(needle: list[str]) -> list[list[str]]:
    """Return command spellings equivalent to the detected canonical command."""
    candidates = [needle]
    if len(needle) >= 3 and needle[1] == "run":
        package_manager = needle[0]
        script_name = needle[2]
        if package_manager in {"npm", "pnpm", "yarn", "bun"}:
            candidates.append([package_manager, script_name])
    if len(needle) == 1 and "/" in needle[0]:
        candidates.extend([["bash", needle[0]], ["sh", needle[0]]])
    if needle == ["pytest"]:
        candidates.extend(
            [
                ["python", "-m", "pytest"],
                ["python3", "-m", "pytest"],
                ["uv", "run", "pytest"],
                ["poetry", "run", "pytest"],
                ["pipenv", "run", "pytest"],
            ]
        )
    return candidates


def _output_proves_pass(output: str) -> bool:
    """Whether a test runner's own summary line proves the run passed.

    oct24: the only proof a pipeline otherwise destroys. ``pytest -q | tail``
    loses the test's exit status (the shell reports tail's), but the runner
    still prints its verdict. Accept the unambiguous summary forms only —
    an explicit failure/error count of 0, or "N passed" with no failure token
    anywhere in the captured text.
    """
    text = (output or "").strip()
    if not text:
        return False
    last = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not last:
        return False
    tail_text = "\n".join(last[-3:]).lower()
    if re.search(r"\b\d+\s+(failed|error|errors)\b", tail_text):
        return False
    if "passed" not in tail_text:
        return False
    return bool(re.search(r"\b\d+\s+passed\b", tail_text))


def _find_canonical_match(
    command: str,
    canonical_commands: list[str],
    exit_code: int,
    output: str = "",
) -> Optional[tuple[str, list[str]]]:
    """Return ``(canonical, trailing_args)`` for the first detected command."""

    segments = _split_shell_segments(command)
    proves = _output_proves_pass(output) if int(exit_code) == 0 else False
    for canonical in canonical_commands:
        needle = _canonical_tokens(canonical)
        if not needle:
            continue
        for index, segment in enumerate(segments):
            candidate_tokens = _strip_command_prefix(segment.tokens)
            # The executable may be selected by an absolute/venv path. Only
            # normalize the known Python/pytest executable, never arbitrary
            # tokens (which would turn `echo pytest` into evidence).
            if needle == ["pytest"] and candidate_tokens:
                executable = Path(candidate_tokens[0]).name
                if re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable):
                    candidate_tokens = ["python", *candidate_tokens[1:]]
                elif executable == "pytest":
                    candidate_tokens = ["pytest", *candidate_tokens[1:]]
            for candidate in _equivalent_needles(needle):
                if (
                    candidate_tokens[:len(candidate)] == candidate
                    and _exit_status_is_attributable(segments, index, exit_code, proves)
                ):
                    return canonical, candidate_tokens[len(candidate):]
    return None


def _kind_for_command(canonical: str) -> str:
    lowered = canonical.lower()
    if any(word in lowered for word in ("lint", "eslint", "ruff")):
        return "lint"
    if any(word in lowered for word in ("typecheck", "tsc", "mypy", "pyright", "ty")):
        return "typecheck"
    if "build" in lowered:
        return "build"
    if "fmt" in lowered or "format" in lowered:
        return "format"
    if "check" in lowered and "test" not in lowered:
        return "check"
    return "test"


def _looks_like_target(arg: str) -> bool:
    if not arg or arg.startswith("-") or "=" in arg:
        return False
    return (
        "/" in arg
        or "\\" in arg
        or "::" in arg
        or arg.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".java"))
        or arg.startswith(("test_", "tests", "spec", "__tests__"))
    )


def _scope_for_args(args: list[str]) -> str:
    return "targeted" if any(_looks_like_target(arg) for arg in args) else "full"


def _is_under_temp_dir(token: str) -> bool:
    if not token or token.startswith("-"):
        return False
    try:
        path = Path(token).expanduser()
        if not path.is_absolute():
            return False
        resolved = path.resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        return resolved == temp_root or temp_root in resolved.parents
    except Exception:
        return False


def _is_under_root(token: str, root: str | Path | None) -> bool:
    if not root:
        return False
    try:
        path = Path(token).expanduser().resolve()
        root_path = Path(root).expanduser().resolve()
        return path == root_path or root_path in path.parents
    except Exception:
        return False


def _is_temp_script_path(token: str, root: str | Path | None) -> bool:
    try:
        name = Path(token).expanduser().name
    except Exception:
        return False
    return (
        name.startswith(_AD_HOC_SCRIPT_NAME_PREFIXES)
        and _is_under_temp_dir(token)
        and not _is_under_root(token, root)
    )


def _ad_hoc_script_args(tokens: list[str], root: str | Path | None) -> Optional[list[str]]:
    candidate_tokens = _strip_command_prefix(tokens)
    if not candidate_tokens:
        return None
    command = candidate_tokens[0]
    if _is_temp_script_path(command, root):
        return candidate_tokens[1:]
    if command in {"python", "python3", "node", "bash", "sh", "ruby", "perl"}:
        for idx, token in enumerate(candidate_tokens[1:], start=1):
            if token == "--":
                continue
            if _is_temp_script_path(token, root):
                return candidate_tokens[idx + 1:]
            if not token.startswith("-"):
                return None
    return None


def _find_ad_hoc_match(
    command: str,
    root: str | Path | None,
    exit_code: int = 0,
) -> Optional[list[str]]:
    # Try both posix=True (default) and posix=False (Windows backslash paths)
    # so ad-hoc verification scripts with backslash paths are matched on Windows.
    for posix in (True, False):
        segments = _split_shell_segments(command, posix=posix)
        for index, segment in enumerate(segments):
            trailing_args = _ad_hoc_script_args(segment.tokens, root)
            if trailing_args is not None and _exit_status_is_attributable(
                segments, index, exit_code
            ):
                return trailing_args
    return None


def _summarize_output(output: str) -> str:
    text = (output or "").strip()
    if len(text) <= _MAX_OUTPUT_SUMMARY_CHARS:
        return text
    head = _MAX_OUTPUT_SUMMARY_CHARS // 3
    tail = _MAX_OUTPUT_SUMMARY_CHARS - head
    return (
        text[:head]
        + f"\n... [{len(text) - _MAX_OUTPUT_SUMMARY_CHARS} chars omitted] ...\n"
        + text[-tail:]
    )


def _prune_old_events(conn: sqlite3.Connection, *, session_id: str, root: str) -> None:
    """Bound ledger growth without deleting the current state pointer."""
    cutoff = _retention_cutoff()
    conn.execute(
        """
        DELETE FROM verification_events
        WHERE session_id = ?
          AND root = ?
          AND id NOT IN (
              SELECT id FROM verification_events
              WHERE session_id = ? AND root = ?
              ORDER BY id DESC
              LIMIT ?
          )
        """,
        (session_id, root, session_id, root, _MAX_EVENTS_PER_SESSION_ROOT),
    )
    conn.execute(
        """
        DELETE FROM verification_state
        WHERE (
            last_edit_at IS NOT NULL
            AND last_edit_at < ?
        )
        OR (
            last_edit_at IS NULL
            AND last_event_id IN (
                SELECT id FROM verification_events
                WHERE created_at < ?
            )
        )
        """,
        (cutoff, cutoff),
    )
    conn.execute(
        """
        DELETE FROM verification_events
        WHERE created_at < ?
          AND id NOT IN (
              SELECT last_event_id FROM verification_state
              WHERE last_event_id IS NOT NULL
          )
        """,
        (cutoff,),
    )
    conn.execute(
        """
        DELETE FROM verification_events
        WHERE id NOT IN (
            SELECT id FROM verification_events
            ORDER BY id DESC
            LIMIT ?
        )
          AND id NOT IN (
              SELECT last_event_id FROM verification_state
              WHERE last_event_id IS NOT NULL
          )
        """,
        (_MAX_TOTAL_UNREFERENCED_EVENTS,),
    )


def classify_verification_command(
    command: str,
    *,
    cwd: str | Path | None = None,
    session_id: str | None = None,
    exit_code: int = 0,
    output: str = "",
) -> Optional[VerificationEvidence]:
    """Classify a terminal command as verification evidence, if applicable."""

    if not command or not isinstance(command, str):
        return None
    try:
        from agent.coding_context import project_facts_for

        facts = project_facts_for(cwd)
    except Exception:
        facts = None
    if not facts:
        return None

    verify_commands = list(facts.get("verifyCommands") or [])
    match = _find_canonical_match(command, verify_commands, int(exit_code), output)
    is_ad_hoc = False
    if match is None and not verify_commands:
        ad_hoc_args = _find_ad_hoc_match(command, facts.get("root"), int(exit_code))
        if ad_hoc_args is not None:
            match = ("ad-hoc verification script", ad_hoc_args)
            is_ad_hoc = True
    if match is None:
        return None

    canonical, trailing_args = match
    return VerificationEvidence(
        command=command,
        canonical_command=canonical,
        kind="ad_hoc" if is_ad_hoc else _kind_for_command(canonical),
        scope="targeted" if is_ad_hoc else _scope_for_args(trailing_args),
        status="passed" if int(exit_code) == 0 else "failed",
        exit_code=int(exit_code),
        cwd=str(Path(cwd or ".").resolve()),
        root=str(facts.get("root") or Path(cwd or ".").resolve()),
        session_id=str(session_id or "default"),
        output_summary=_summarize_output(output),
    )


def record_terminal_result(
    *,
    command: str,
    cwd: str | Path | None,
    session_id: str | None,
    exit_code: int,
    output: str = "",
) -> Optional[dict[str, Any]]:
    """Record a foreground terminal result when it is verification evidence.

    oct23: evidence must be anchored to the *workspaces that own the changed
    paths*, not to the session's last ``cd``. The old single-cwd classify keyed
    off ``command_cwd`` (the recorded session cwd, i.e. the most recent ``cd``),
    so a pytest run in ``/root/.hermes/scripts`` — whose last ``cd`` happened
    to land in ``/root/family-budget-bot`` — was classified under the *other*
    root's ``verifyCommands`` and the ``scripts/`` row stayed
    ``unverified``/``stale`` no matter how often the correct command was
    re-run ("the 124-passed global pytest"). We now classify the command
    against every known project root, prefer the cwd-derived root when it
    matches, and record the evidence under each matching root so the
    verify-on-stop guard finds it regardless of which workspace's changed
    paths it is auditing.
    """
    roots = _candidate_evidence_roots(command, cwd)
    recorded: Optional[dict[str, Any]] = None
    for root in roots:
        evidence = classify_verification_command(
            command,
            cwd=root,
            session_id=session_id,
            exit_code=exit_code,
            output=output,
        )
        if evidence is None:
            continue
        rec = _insert_evidence(evidence)
        if rec is not None and recorded is None:
            recorded = rec
    return recorded


def _candidate_evidence_roots(command: str, cwd: str | Path | None) -> list[str]:
    """Return the project roots against which *command* should be classified.

    The cwd-derived root comes first (it wins the match when it is a valid
    verify workspace); any other known project root whose manifest or a test
    file makes it a verification workspace is appended as a fallback. The cwd
    root is de-duplicated so we never classify the same root twice.
    """
    from pathlib import Path as _P
    from agent.coding_context import project_facts_for, _resolve_cwd, _git_root, _marker_root

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(root: str | Path | None) -> None:
        if not root:
            return
        try:
            resolved = str(_P(str(root)).resolve())
        except Exception:
            return
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)

    # 1) cwd-derived root (primary): the workspace the command is actually in.
    _add(cwd)

    # 2) fallback: every root the command *mentions* (paths in it) that is a
    #    project root. This is what lets a pytest run whose session cwd points
    #    elsewhere still anchor evidence to the workspace named in the command.
    for token in re.split(r"\s+", command or ""):
        if "/" not in token:
            continue
        candidate = _P(token).expanduser()
        if not candidate.exists():
            continue
        try:
            resolved = candidate.resolve()
        except Exception:
            continue
        _add(resolved)

    # 3) fallback: the cwd's git root and its parent roots (covers a
    #    subdirectory-of-workspace command).
    if cwd:
        try:
            _add(_git_root(_resolve_cwd(cwd)))
            _add(_marker_root(_resolve_cwd(cwd)))
            parent = _P(str(cwd)).resolve().parent
            _add(_git_root(parent))
            _add(_marker_root(parent))
        except Exception:
            pass

    return ordered


def record_verify_run(
    *,
    root: str | Path,
    session_id: str | None = None,
    ok: bool,
    command: str = "hermes verify",
    scope: str = "full",
    output: str = "",
) -> Optional[dict[str, Any]]:
    """Record a completed ``hermes verify`` run as verification evidence.

    Explicit CLI-side write: unlike :func:`record_terminal_result` there is
    nothing to classify — the caller (the ``hermes verify`` command) already
    knows the run was a verification pass and whether it succeeded. A passing
    run marks the workspace ``passed`` for the verify-on-stop guard exactly
    like a passing canonical test command would; a failing run records the
    failure so the guard keeps asking for a fix.

    ``root`` is re-resolved through :func:`agent.coding_context.project_facts_for`
    so the recorded workspace root matches what :func:`verification_status`
    derives when the stop guard later looks the evidence up.
    """
    try:
        from agent.coding_context import project_facts_for

        facts = project_facts_for(root)
    except Exception:
        facts = None

    resolved = str(Path(root).resolve())
    evidence = VerificationEvidence(
        command=command,
        canonical_command="hermes verify",
        kind="verify",
        scope=scope if scope in {"full", "targeted"} else "full",
        status="passed" if ok else "failed",
        exit_code=0 if ok else 1,
        cwd=resolved,
        root=str((facts or {}).get("root") or resolved),
        session_id=str(session_id or "default"),
        output_summary=_summarize_output(output),
    )
    return _insert_evidence(evidence)


def _path_version(raw: str) -> str | None:
    """Content and permission binding; unreadable/non-files fail closed."""
    try:
        path = Path(raw)
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_size > 16 * 1024 * 1024:
            return None
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            return None
        return f"{after.st_mode}:{digest}"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None


# ─── nov15: committed changes are not pending work ───────────────────────────
# NOV15_COMMITTED_EDIT_NOT_STALE
# A workspace row marks the session's last edit time, and ANY later edit flips
# the verdict to 'stale' — even when that edit was committed minutes ago and the
# working tree is clean for the path. Consequence measured nov15: a file already
# in HEAD kept demanding a re-run, and a label that cries wolf gets ignored —
# the exact failure mode that made `drift rc=2` useless (8 false positives of 8).
#
# The verdict must answer "is the WORK verified", not "was the FILE touched".
# A path whose content on disk equals its content in HEAD carries no pending
# change, so it cannot invalidate evidence by mere mtime.
_COMMITTED_CACHE: dict[tuple[str, str], bool] = {}


def _path_matches_head(path_raw: str, root: str) -> bool:
    """True when the file content is byte-identical to HEAD.

    Fails closed (False) on every uncertainty: no repo, no commit for the path,
    git missing, command error. Untracked counts as not-committed, because an
    untracked file genuinely is pending work.

    Deliberately NOT cached: the answer depends on the working tree, which moves
    between calls. A cache keyed on (path, root) served a stale `True` for a file
    edited after the first query — caught by negative control, not by review.
    """
    import subprocess

    verdict = False
    try:
        resolved = os.path.realpath(path_raw)
        repo = subprocess.run(
            ["git", "-C", os.path.dirname(resolved) or root, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if repo.returncode == 0 and repo.stdout.strip():
            top = repo.stdout.strip()
            rel = os.path.relpath(resolved, top)
            # `git cat-file -e HEAD:<path>` proves the path exists in HEAD;
            # `git diff --quiet HEAD -- <path>` proves the WORKING content equals it.
            diff = subprocess.run(
                ["git", "-C", top, "diff", "--quiet", "HEAD", "--", rel],
                capture_output=True, text=True, timeout=10, check=False,
            )
            tracked = subprocess.run(
                ["git", "-C", top, "cat-file", "-e", f"HEAD:{rel}"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            verdict = diff.returncode == 0 and tracked.returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        verdict = False
    return verdict



def _insert_evidence(evidence: VerificationEvidence) -> dict[str, Any]:
    """Insert a classified evidence row and repoint the workspace state."""
    created_at = _utc_now()
    with _DB_LOCK:
        with _transaction() as conn:
            previous = conn.execute(
                "SELECT changed_paths_json, verified_paths_json FROM verification_state "
                "WHERE session_id = ? AND root = ?",
                (evidence.session_id, evidence.root),
            ).fetchone()
            paths = set()
            if previous is not None:
                paths.update(json.loads(previous["changed_paths_json"] or "[]"))
                paths.update(json.loads(previous["verified_paths_json"] or "{}"))
            versions = {}
            for raw in paths:
                path = Path(raw).expanduser()
                if not path.is_absolute():
                    path = Path(evidence.root) / path
                versions[str(path)] = _path_version(str(path))
            cur = conn.execute(
                """
                INSERT INTO verification_events(
                    created_at, session_id, cwd, root, command, canonical_command,
                    kind, scope, status, exit_code, output_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    evidence.session_id,
                    evidence.cwd,
                    evidence.root,
                    evidence.command,
                    evidence.canonical_command,
                    evidence.kind,
                    evidence.scope,
                    evidence.status,
                    evidence.exit_code,
                    evidence.output_summary,
                ),
            )
            if cur.lastrowid is None:
                raise RuntimeError("verification event insert did not return an id")
            event_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO verification_state(
                    session_id, root, last_event_id, last_edit_at, changed_paths_json,
                    verified_paths_json
                ) VALUES (?, ?, ?, NULL, '[]', ?)
                ON CONFLICT(session_id, root) DO UPDATE SET
                    last_event_id = excluded.last_event_id,
                    last_edit_at = NULL,
                    changed_paths_json = '[]',
                    verified_paths_json = excluded.verified_paths_json
                """,
                (evidence.session_id, evidence.root, event_id, json.dumps(versions, sort_keys=True)),
            )
            _prune_old_events(conn, session_id=evidence.session_id, root=evidence.root)
            conn.commit()

    return {"id": event_id, **evidence.__dict__, "created_at": created_at}


def mark_workspace_edited(
    *,
    session_id: str | None,
    cwd: str | Path | None,
    paths: list[str] | tuple[str, ...] | None = None,
) -> Optional[dict[str, Any]]:
    """Mark verification evidence stale after a successful file edit."""

    try:
        from agent.coding_context import project_facts_for

        facts = project_facts_for(cwd)
    except Exception:
        facts = None
    if not facts:
        return None

    sid = str(session_id or "default")
    root = str(facts.get("root") or Path(cwd or ".").resolve())
    changed_paths = sorted({str(p) for p in (paths or []) if p})
    edited_at = _utc_now()

    with _DB_LOCK:
        with _transaction() as conn:
            row = conn.execute(
                """
                SELECT changed_paths_json FROM verification_state
                WHERE session_id = ? AND root = ?
                """,
                (sid, root),
            ).fetchone()
            existing: set[str] = set()
            if row is not None:
                try:
                    existing = set(json.loads(row["changed_paths_json"] or "[]"))
                except (TypeError, ValueError):
                    existing = set()
            merged = sorted((existing | set(changed_paths)))[-200:]
            conn.execute(
                """
                INSERT INTO verification_state(
                    session_id, root, last_event_id, last_edit_at, changed_paths_json
                ) VALUES (?, ?, NULL, ?, ?)
                ON CONFLICT(session_id, root) DO UPDATE SET
                    last_edit_at = excluded.last_edit_at,
                    changed_paths_json = excluded.changed_paths_json
                """,
                (sid, root, edited_at, json.dumps(merged)),
            )
            conn.commit()

    return {"session_id": sid, "root": root, "last_edit_at": edited_at, "changed_paths": changed_paths}


def verification_status(
    *,
    session_id: str | None,
    cwd: str | Path | None,
) -> dict[str, Any]:
    """Return the best known verification state for a session/workspace."""

    try:
        from agent.coding_context import project_facts_for

        facts = project_facts_for(cwd)
    except Exception:
        facts = None
    if not facts:
        return {"status": "not_applicable", "evidence": None}

    sid = str(session_id or "default")
    root = str(facts.get("root") or Path(cwd or ".").resolve())
    with _DB_LOCK:
        with _transaction() as conn:
            state = conn.execute(
                """
                SELECT session_id, last_event_id, last_edit_at, changed_paths_json,
                       verified_paths_json
                FROM verification_state
                WHERE session_id = ? AND root = ?
                """,
                (sid, root),
            ).fetchone()
            if state is None:
                return {
                    "status": "unverified",
                    "evidence": None,
                    "root": root,
                    "session_id": sid,
                    "changed_paths": [],
                }
            event = None
            versions_source = state["verified_paths_json"]
            if state["last_event_id"] is not None:
                event = conn.execute(
                    "SELECT * FROM verification_events WHERE id = ?",
                    (state["last_event_id"],),
                ).fetchone()

            # oct25: a workspace's verification state is not owned by whichever
            # session happens to ask. Before, the row was keyed strictly on
            # (session_id, root), so an interactive session that edited a file
            # stayed 'stale' forever even after a cron session re-ran the same
            # suite green in the same workspace — the recurring "stale pytest
            # from /root/family-budget-bot" report. Adopt the newest passing
            # evidence recorded for this root by any session, but only when it
            # is NEWER than our own last edit (a later edit still invalidates).
            if state["last_edit_at"] is not None or event is None:
                rival = conn.execute(
                    """
                    SELECT e.* FROM verification_events e
                    JOIN verification_state s ON s.last_event_id = e.id
                    WHERE s.root = ? AND s.session_id <> ?
                      AND e.status = 'passed'
                      AND (? IS NULL OR e.created_at > ?)
                    ORDER BY e.created_at DESC
                    LIMIT 1
                    """,
                    (root, sid, state["last_edit_at"], state["last_edit_at"]),
                ).fetchone()
                if rival is not None and (
                    event is None or rival["created_at"] > event["created_at"]
                ):
                    event = rival
                    # The adopted evidence carries the digests ITS session
                    # verified; re-checking against our own (older) snapshot
                    # would fail closed on files we never re-ran.
                    rival_state = conn.execute(
                        "SELECT verified_paths_json FROM verification_state "
                        "WHERE session_id = ? AND root = ?",
                        (rival["session_id"], root),
                    ).fetchone()
                    if rival_state is not None:
                        versions_source = rival_state["verified_paths_json"]

    changed_paths: list[str] = []
    try:
        changed_paths = json.loads(state["changed_paths_json"] or "[]")
    except (TypeError, ValueError):
        changed_paths = []

    # HANDOFF_PATCH_NOV16_PENDING_PATHS
    # nov16: "touched" is not "pending".  A path the session edited and then
    # reverted (``git checkout`` / a manual undo) is byte-identical to HEAD
    # again, so there is nothing left to re-run for it -- yet it stayed in
    # ``changed_paths`` forever and made the marker look like it keyed on the
    # fact of touching rather than on content.  ``_path_matches_head`` already
    # decides the verdict by content; expose that split so callers can tell a
    # reverted file from real pending work.
    pending_paths = [
        p for p in changed_paths
        if not (isinstance(p, str) and _path_matches_head(p, root))
    ]

    if event is None:
        return {
            "status": "unverified",
            "evidence": None,
            "root": root,
            "session_id": sid,
            "changed_paths": changed_paths,
            "pending_paths": pending_paths,
        }

    evidence = dict(event)
    if state["last_edit_at"] and state["last_edit_at"] > evidence["created_at"]:
        # nov15: a newer EDIT time does not invalidate evidence by itself. If
        # every path that edit touched is byte-identical to HEAD, the work the
        # evidence proved is still the work on disk — there is nothing pending
        # to re-run. Anything uncommitted (or unknown) keeps the old verdict.
        pending = pending_paths
        status = "stale" if pending else evidence["status"]
    else:
        status = evidence["status"]
    if status == "passed":
        try:
            versions = json.loads(versions_source or "null")
            if not isinstance(versions, dict) or any(
                not isinstance(version, str) or _path_version(path) != version
                for path, version in versions.items()
            ):
                status = "stale"
        except (TypeError, ValueError, OSError):
            status = "stale"
    return {
        "status": status,
        "evidence": evidence,
        "root": root,
        "session_id": sid,
        "changed_paths": changed_paths,
        "pending_paths": pending_paths,
        # oct25: expose the snapshot the passing evidence actually bound to, so
        # callers can tell WHICH paths this run proved instead of trusting the
        # row's status to mean "this workspace is verified".
        "verified_paths": sorted(json.loads(versions_source or "{}")) if versions_source else [],
    }


def verified_paths_for_row(status: dict[str, Any] | None) -> set[str]:
    """Resolved paths a recorded passing snapshot covered.

    ``verification_status`` returns ``verified_paths`` already filtered to the
    snapshot whose versions still match on disk. Anything absent from it was
    never proven by that run, even when the row reads ``passed``.
    """
    if not isinstance(status, dict):
        return set()
    raw = status.get("verified_paths") or []
    resolved: set[str] = set()
    for path in raw:
        if not isinstance(path, str):
            continue
        try:
            resolved.add(os.path.realpath(path))
        except OSError:
            continue
    return resolved
