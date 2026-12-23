#!/usr/bin/env python3
"""Shared helpers for the ``amux-spawn`` launcher and its producer/read hooks.

This is the single source of truth (Phase-0 decision 2) for:

- amux paths: the sessions dir (``~/.amux/sessions``) and the spawn handle
  registry (``~/.amux/spawn``), with the global spawn lock.
- name <-> handle <-> workspace-prefix resolution.
- the ``amux-<name>`` parent lookup (cf. ``resolve_amux_session`` in
  ``notification_hook.py``) and reading ``CC_DIR`` / ``CC_FLAGS`` from a parent
  session's ``.env``.
- atomic handle read/write (tmp file + rename) against the schema in
  architecture s6.0.
- deterministic transcript path computation (encodes both ``/`` and ``.``).

10-01 owns this module; 10-02 (producer) / 10-03 (reads) / 10-05 (attach) import
it rather than re-implementing any of the above. **No task invents handle fields
outside the architecture s6.0 list.**

Everything here is fail-soft: helpers return ``None`` / empty rather than raising
on a missing or malformed file, so a hook built on top can keep the fail-open
convention.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # pragma: no cover - exercised only on Python 3.9/3.10
    import tomli as tomllib  # type: ignore[no-redef]

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Paths ──────────────────────────────────────────────────────────────────

# amux honors CC_HOME (see /usr/local/bin/amux); mirror it so amux-spawn and amux
# always agree on where session env files live.
AMUX_HOME = Path(os.environ.get("CC_HOME", str(Path.home() / ".amux")))
AMUX_SESSIONS_DIR = AMUX_HOME / "sessions"
# Spawn handle registry (tracked sessions only) + the single global spawn lock.
SPAWN_DIR = AMUX_HOME / "spawn"
SPAWN_LOCK = SPAWN_DIR / ".lock"

CLAUDE_DIR = Path.home() / ".claude"
CLAUDE_PROJECTS_DIR = CLAUDE_DIR / "projects"

AMUX_TMUX_PREFIX = "amux-"

# Fork-bomb backstop (Decision 4 / architecture s8): per-workspace cap on
# concurrent live tracked sessions.
DEFAULT_MAX_SESSIONS = 16

# Default --stuck-after, in seconds (D-Stuck: 10m). Mirrors the BRD default.
DEFAULT_STUCK_AFTER_S = 600


def ensure_dirs() -> None:
    """Create the amux sessions + spawn dirs if missing (idempotent)."""
    AMUX_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    SPAWN_DIR.mkdir(parents=True, exist_ok=True)


# ── Transcript path ─────────────────────────────────────────────────────────

def encode_project_dir(abs_dir: str) -> str:
    """Encode an absolute workspace dir the way Claude Code names its project dir.

    Verified against ``~/.claude/projects/``: **both** ``/`` and ``.`` map to
    ``-`` while ``_`` is kept. E.g. ``/home/anton/.local/x`` ->
    ``-home-anton--local-x`` (the leading ``/`` and the dot in ``.local`` each
    become a ``-``, yielding the double dash). A slash-only formula breaks on a
    dir containing a dot (architecture s6 note).
    """
    return re.sub(r"[/.]", "-", abs_dir)


def transcript_path_for(abs_dir: str, session_id: str) -> str:
    """Deterministic transcript path = projects/<enc-dir>/<session_id>.jsonl.

    Prefer capturing the real path from the first ``Stop`` payload (10-02); this
    is the spawn-time best guess so the handle is never empty.
    """
    enc = encode_project_dir(abs_dir)
    return str(CLAUDE_PROJECTS_DIR / enc / f"{session_id}.jsonl")


def transcript_mtime(transcript_path: str | None) -> float | None:
    """Return the transcript file's mtime (epoch float), or None if absent."""
    if not transcript_path:
        return None
    try:
        return os.path.getmtime(transcript_path)
    except OSError:
        return None


def artifact_status(path: str | None) -> str:
    """Return the status of a recorded artifact path (BRD §4.4, task 37-04).

    Three states, separating meanings that ``transcript_mtime`` conflated:

    - ``"absent"``  — no path was recorded (None or empty string).
    - ``"missing"`` — a path is recorded but the file does not exist.
    - ``"present"`` — the file exists.

    This distinction is critical for visible failure: a stat against a
    never-created artifact returning ``None`` was previously indistinguishable
    from "no path recorded", causing silent false-negatives (evidence.md §2).
    """
    if not path:
        return "absent"
    try:
        return "present" if os.path.exists(path) else "missing"
    except OSError:
        return "missing"


# ── tmux / amux name resolution ───────────────────────────────────────────────

def tmux_session_name(name: str) -> str:
    """The tmux session name amux wraps a session in: ``amux-<name>``."""
    return f"{AMUX_TMUX_PREFIX}{name}"


def tmux_has_session(name: str) -> bool:
    """True iff the amux session ``name`` has a live tmux session.

    Uses the ``=`` exact-match prefix so ``foo`` does not match ``foo-worker``
    (same guard amux's ``is_running`` uses).
    """
    if not shutil.which("tmux"):
        return False
    try:
        result = subprocess.run(
            ["tmux", "has-session", "-t", f"={tmux_session_name(name)}"],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        return False
    return result.returncode == 0


def tmux_pane_dead(name: str) -> bool:
    """True iff the live tmux session for ``name`` has only dead panes.

    A session outlives its process when ``remain-on-exit`` is on: tmux keeps
    the session with a dead pane. ``list-panes -s`` lists every pane of the
    session; the session counts as dead only when every pane reports
    ``pane_dead == 1``. Any error or a missing session returns False — callers
    check :func:`tmux_has_session` first and treat "unknown" as alive (the
    safe answer for a resume, which must never start a second process).
    """
    if not shutil.which("tmux"):
        return False
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-s", "-t", f"={tmux_session_name(name)}",
             "-F", "#{pane_dead}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    flags = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return bool(flags) and all(flag == "1" for flag in flags)


def tmux_kill_session(name: str) -> None:
    """Kill the tmux session for ``name`` (exact match), fail-soft.

    Only the tmux session goes: amux's ``<name>.env`` and ``<name>.meta.json``
    stay, unlike ``amux rm`` — a resume needs both (``CC_FLAGS`` and the
    Claude session id).
    """
    if not shutil.which("tmux"):
        return
    try:
        subprocess.run(
            ["tmux", "kill-session", "-t", f"={tmux_session_name(name)}"],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass


def resolve_amux_session() -> str | None:
    """Return the *current* pane's amux session name, or None.

    Mirrors ``notification_hook.resolve_amux_session``: the current pane's tmux
    session name is the source of truth (``CC_DIR``/``CC_NAME`` are not exported
    into the session). Returns the bare amux name (``claude-hooks-2``), or None
    when not in tmux / not an ``amux-`` session.
    """
    pane = os.environ.get("TMUX_PANE")
    if not pane or not shutil.which("tmux"):
        return None
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane, "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    session_name = result.stdout.strip()
    if not session_name.startswith(AMUX_TMUX_PREFIX):
        return None
    amux_name = session_name[len(AMUX_TMUX_PREFIX):]
    return amux_name or None


def session_label(cwd: str) -> tuple[str, bool]:
    """The name a Telegram message shows for this session: ``(label, is_amux)``.

    An amux-hosted session is labelled with its amux name — the ID ``tmux ls``
    and the tmux status bar show. Any other session gets the basename of its
    *project* directory (``CLAUDE_PROJECT_DIR``, set by Claude Code for hooks);
    the hook payload's ``cwd`` is only the last resort, because it follows the
    session's ``cd`` and so renames the session mid-run.
    """
    amux_name = resolve_amux_session()
    if amux_name:
        return amux_name, True
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd).name, False


# ── amux session .env parsing ────────────────────────────────────────────────

def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a ``KEY="value"`` amux session env file into a dict.

    amux writes simple ``KEY="value"`` lines (double-quoted). We strip a single
    matching pair of surrounding quotes; comments / blanks are ignored. Returns
    an empty dict on any error (fail-soft).
    """
    env: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return env
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            env[key] = val
    return env


def read_session_env(name: str) -> dict[str, str]:
    """Read ``~/.amux/sessions/<name>.env`` into a dict (empty if absent)."""
    return _parse_env_file(AMUX_SESSIONS_DIR / f"{name}.env")


def parent_cc_dir(parent_name: str) -> str | None:
    """Absolute ``CC_DIR`` of a parent amux session, or None."""
    env = read_session_env(parent_name)
    cc_dir = env.get("CC_DIR", "").strip()
    return cc_dir or None


def parent_cc_flags(parent_name: str) -> list[str]:
    """Tokenized ``CC_FLAGS`` of a parent amux session (empty if absent)."""
    env = read_session_env(parent_name)
    flags = env.get("CC_FLAGS", "").strip()
    if not flags:
        return []
    return flags.split()


def extract_flag_value(flags: list[str], flag: str) -> str | None:
    """Return the value of ``flag`` within a flag token list, else None.

    Handles both ``--flag value`` (space form) and ``--flag=value`` (equals
    form). A bare ``flag`` at the end of the list (no following value) returns
    None rather than raising IndexError.
    """
    for i, tok in enumerate(flags):
        if tok == flag and i + 1 < len(flags):
            return flags[i + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return None


def extract_model_flag(flags: list[str]) -> str | None:
    """Return the value of ``--model`` within a flag token list, else None."""
    return extract_flag_value(flags, "--model")


# ── Naming ────────────────────────────────────────────────────────────────────

def workspace_prefix(abs_dir: str) -> str:
    """Naming prefix for a workspace = ``basename(resolved-dir)`` (D-Name)."""
    return Path(abs_dir).name


def list_amux_names() -> set[str]:
    """All amux session names known to amux (from ``amux ls``).

    Parses the leading ``  N  <name>  <dir>`` columns. Best-effort: returns an
    empty set if amux is unavailable.
    """
    names: set[str] = set()
    if not shutil.which("amux"):
        return names
    try:
        result = subprocess.run(
            ["amux", "ls"], capture_output=True, text=True, timeout=10
        )
    except Exception:
        return names
    if result.returncode != 0:
        return names
    for line in result.stdout.splitlines():
        parts = line.split()
        # Expected shape: "<index> <name> <dir> ...".
        if len(parts) >= 2 and parts[0].isdigit():
            names.add(parts[1])
    return names


def list_amux_sessions_with_dirs() -> list[tuple[str, str]]:
    """Return ``[(name, dir), ...]`` for all amux sessions (from ``amux ls``).

    Parses the ``  N  <name>  <dir>`` columns. The current session (marked with
    ``*``) is included. Returns an empty list on any error (fail-soft).

    Used by the attach resolver and the completion script helper. The ordering
    preserves amux's output order (by session index).
    """
    sessions: list[tuple[str, str]] = []
    if not shutil.which("amux"):
        return sessions
    try:
        result = subprocess.run(
            ["amux", "ls"], capture_output=True, text=True, timeout=10
        )
    except Exception:
        return sessions
    if result.returncode != 0:
        return sessions
    for line in result.stdout.splitlines():
        # Strip the trailing current-session marker (``*``) before splitting.
        # A line looks like one of:
        #   " 1  name  /some/dir"
        #   " 3* name  /some/dir"
        # The ``*`` is attached to the index (column 0).
        parts = line.split()
        if len(parts) < 3:
            continue
        idx_part = parts[0].rstrip("*")
        if not idx_part.isdigit():
            continue
        name = parts[1]
        session_dir = parts[2]
        sessions.append((name, session_dir))
    return sessions


# Resolution result kinds (returned by resolve_attach_target).
ATTACH_EXACT = "exact"        # Single unambiguous match → name.
ATTACH_AMBIGUOUS = "ambiguous"  # Multiple candidates → list of names.
ATTACH_NOT_FOUND = "not_found"  # No match at all.


def resolve_attach_target(
    suffix: str | None,
    cwd: str | None = None,
) -> tuple[str, str | list[str]]:
    """Resolve a fuzzy attach request to a single amux session name (D-Switch).

    Algorithm (architecture §3 / D-Name / D-Switch):

    1. Compute ``prefix = workspace_prefix(cwd)`` from ``cwd`` (or the current
       working directory when ``cwd`` is None). This is the SAME ``basename``
       algorithm 10-01 uses for naming — sharing this helper is the Phase-0
       invariant that keeps ``a <suffix>`` aligned with ``spawn``.

    2. Target name = ``<prefix>-<suffix>`` when ``suffix`` is given, else the
       bare ``<prefix>`` (``a`` with no suffix → workspace's root session).

    3. Look up the target name in ``amux ls`` (exact match first — no fuzzy
       expansion here; ``amux attach`` itself is fuzzy).

    4. If the cwd-prefix yields NO match (e.g. running from a subdir where
       ``basename(cwd)`` does not appear in any session name):
       - Fall back to fuzzy match across the WHOLE session list (D-Switch):
         any session whose name **contains** the suffix substring (case-
         insensitive). Rank current-workspace sessions FIRST (those whose
         recorded dir starts with the cwd's parent, or equals cwd).
       - If the fallback yields exactly one candidate → use it.
       - If it yields multiple → AMBIGUOUS (list them); never guess.

    5. If no match anywhere → NOT_FOUND.

    Returns ``(kind, payload)`` where:
      - kind == ATTACH_EXACT      → payload is the resolved session name (str).
      - kind == ATTACH_AMBIGUOUS  → payload is a list of candidate names.
      - kind == ATTACH_NOT_FOUND  → payload is the tried target name (str).

    Does NOT call ``tmux has-session``; the caller must confirm liveness and
    choose ``switch-client`` vs ``attach-session``.
    """
    resolved_cwd = os.path.abspath(cwd) if cwd else os.path.abspath(os.getcwd())
    prefix = workspace_prefix(resolved_cwd)

    # Target = <prefix>-<suffix> or bare <prefix> if no suffix.
    target_name = f"{prefix}-{suffix}" if suffix else prefix

    sessions = list_amux_sessions_with_dirs()
    session_names = [name for name, _ in sessions]

    # Step 3: exact match in the full list.
    if target_name in session_names:
        return ATTACH_EXACT, target_name

    # Step 4: cwd-prefix yielded no match → fuzzy fallback across the whole list.
    # Fuzzy = session name CONTAINS the suffix substring (or prefix if no suffix).
    search_term = suffix if suffix else prefix
    if not search_term:
        return ATTACH_NOT_FOUND, target_name

    # Build candidate list, ranking current-workspace sessions first.
    # Workspace sessions take priority: if there are workspace matches we use ONLY
    # those for the unambiguous-vs-ambiguous decision (D-Switch: "rank
    # current-workspace candidates FIRST; if still ambiguous, list rather than
    # guess — never silently attach the wrong workspace").  Cross-workspace
    # candidates are shown only when there are NO workspace matches at all.
    def _is_workspace_session(session_dir: str) -> bool:
        """True if session_dir is the same workspace as cwd or a parent of it."""
        abs_sd = os.path.abspath(session_dir) if session_dir else ""
        return bool(abs_sd and (abs_sd == resolved_cwd or resolved_cwd.startswith(abs_sd + os.sep)))

    ws_candidates: list[str] = []
    other_candidates: list[str] = []
    low_term = search_term.lower()
    for name, sdir in sessions:
        if low_term not in name.lower():
            continue
        if _is_workspace_session(sdir):
            ws_candidates.append(name)
        else:
            other_candidates.append(name)

    # Prefer workspace candidates.  Only fall through to cross-workspace when
    # there are no workspace matches at all (avoids surprising cross-workspace
    # attaches when the workspace has an unambiguous match).
    if ws_candidates:
        if len(ws_candidates) == 1:
            return ATTACH_EXACT, ws_candidates[0]
        # Multiple workspace candidates — genuinely ambiguous within the workspace.
        # Show all matches (workspace first, then cross-workspace) for context.
        return ATTACH_AMBIGUOUS, ws_candidates + other_candidates

    if not other_candidates:
        return ATTACH_NOT_FOUND, target_name
    if len(other_candidates) == 1:
        return ATTACH_EXACT, other_candidates[0]
    return ATTACH_AMBIGUOUS, other_candidates


def name_in_use(name: str) -> bool:
    """True if ``name`` is taken in amux's *full* namespace.

    A name is taken if amux knows it (registered .env) OR a live tmux session
    exists for it. Checking both closes the create-detached TOCTOU window
    (architecture s8): tmux existence is the reservation, and amux ``exec``
    overwrites the ``.env`` unconditionally, so the name must be confirmed free
    inside the lock against both sources.
    """
    if (AMUX_SESSIONS_DIR / f"{name}.env").exists():
        return True
    if name in list_amux_names():
        return True
    return tmux_has_session(name)


def pick_free_name(prefix: str, suffix: str | None = None) -> str:
    """Pick a free amux name for ``prefix`` (D-Name).

    With an explicit ``suffix``: the literal ``<prefix>-<suffix>`` (validated
    free by the caller under the lock; this just composes it). Without one:
    ``<prefix>`` then ``<prefix>-2``, ``<prefix>-3`` ... — first one free.

    Must be called inside the global spawn lock so two concurrent spawns cannot
    pick the same name (the name is reserved by creating the tmux session while
    still holding the lock).
    """
    if suffix:
        return f"{prefix}-{suffix}"
    if not name_in_use(prefix):
        return prefix
    n = 2
    while True:
        candidate = f"{prefix}-{n}"
        if not name_in_use(candidate):
            return candidate
        n += 1


# ── Handle registry (architecture s6.0 schema + epic-20 s3 migration) ────────

# Provider vocabulary (epic 20 architecture s3 / cross-task invariants 1-2).
PROVIDER_CLAUDE = "claude"
PROVIDER_CODEX = "codex"
PROVIDERS = (PROVIDER_CLAUDE, PROVIDER_CODEX)

# Authoritative field list (architecture s6.0, extended by epic-20 s3). Used for
# schema sanity only.
#
# Epic-20 additions: ``provider``, ``activity_path``, ``result_path``,
# ``process_pid``, ``exit_code``, ``failure``. ``session_id`` predates the
# migration and now carries the Claude UUID *or* the captured Codex thread id.
# ``transcript_path`` is deliberately KEPT during the migration so installed
# Claude hooks and older readers keep working (architecture s3).
#
# Task 20-04 added ``attempt`` (architecture s6/§7: the resume-attempt counter
# that keys cross-segment history — ``item.completed`` ids restart per process,
# so they are unique per segment only). It counts LAUNCH attempts: a handle at
# ``attempt == N`` with fewer than N ``thread.started`` segments in its event
# artifact has an attempt in flight whose evidence has not started arriving.
#
# Epic 37 added ``stopped_at`` (task 37-01): ISO-8601 timestamp of the last
# ``Stop`` event, written by the producer hook.  This is the producer-owned
# turn-end fact that removes the transcript-mtime dependency for "when did
# the turn end" — the hook knows the turn ended and knows when.  Kept
# alongside ``mtime_at_stop`` (which stays for non-breaking compatibility);
# ``stopped_at`` is the authoritative clock once 37-02 lands.
#
# Epic 50 added ``profile``, ``model``, ``effort`` and ``pinned_env`` (task
# 50-01, epic-50 architecture §13.1): what a Claude resume needs to restart a
# driven session on the SAME model and effort (review B1). All four are written
# by ``spawn`` only, for Claude spawns; Codex handles and legacy handles hold
# null, and nothing rewrites an old handle to add them.
#
#   ``profile``     str | None   the ``--profile`` name (``~/.claude/profiles.toml``);
#                                the resume re-exports it, because the same
#                                ``--model fable`` means different models with
#                                and without ``profile.claude``.
#   ``model``       str | None   the ``--model`` value forwarded to amux, as given
#                                (alias or id; the caller's, else the one
#                                inherited from the parent) — never resolved.
#   ``effort``      str | None   the ``--effort`` value forwarded to amux.
#   ``pinned_env``  dict | None  the ``--pin-env KEY=VALUE`` pairs (keys from
#                                :data:`PINNABLE_ENV_KEYS`), re-passed to amux as
#                                ``--env`` on every resume.
HANDLE_FIELDS = (
    "name",
    "provider",
    "session_id",
    "run_id",
    "dir",
    "transcript_path",
    "activity_path",
    "result_path",
    "process_pid",
    "exit_code",
    "failure",
    "attempt",
    "stuck_after_s",
    "state",
    "last_state",
    "last_message",
    "background_tasks",
    "permission_pending",
    "mtime_at_stop",
    "stopped_at",
    "profile",
    "model",
    "effort",
    "pinned_env",
    "created_at",
    "updated_at",
)

# Fields added by epic 50 (task 50-01). Absent from every handle written before
# it; readers treat a missing key as null.
HANDLE_FIELDS_ADDED_50_01 = ("profile", "model", "effort", "pinned_env")

# The environment keys ``spawn --pin-env KEY=VALUE`` accepts (epic-50
# architecture §11.6 / §13.1): the compaction knobs a driven session pins so
# its context is not rewritten behind the driver's back. amux applies them last
# in the pane (``amux --env``), over the profile's value. Non-secret by
# construction — amux inlines ``--env`` on the tmux command line (ps-visible).
PINNABLE_ENV_KEYS = (
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS",
)

# The environment keys ``spawn``/``resume --session-env KEY=VALUE`` accept
# (epic 50, task 50-14): the operator-environment allowlist the epic driver
# snapshots at ``enable`` (epic-50 architecture §21.2) and hands to every
# session it launches. They are exported in the pane (``amux --env``), so they
# override whatever the tmux server's global environment says and whatever PATH
# the creating client had (tmux gives a new session the PATH of the unattached
# client that runs ``new-session``, even over ``new-session -e PATH=``). Never
# recorded in the handle: each launch passes the caller's current values.
# Non-secret by construction (ps-visible, like ``--pin-env``); amux-spawn also
# refuses any key its ``is_secret_key`` flags.
SESSION_ENV_KEYS = (
    "PATH", "GOPATH", "GOROOT", "GOBIN", "CARGO_HOME", "RUSTUP_HOME",
    "NVM_DIR", "NVM_BIN", "NVM_INC", "LANG", "LC_ALL", "LC_CTYPE", "EDITOR",
    "PYENV_ROOT",
)
SESSION_ENV_PREFIXES = ("NVM_",)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def session_env_key_allowed(key: str) -> bool:
    """Is *key* one ``--session-env`` may set? (:data:`SESSION_ENV_KEYS`, or a
    :data:`SESSION_ENV_PREFIXES` key that is a plain shell identifier)."""
    if not isinstance(key, str) or not _ENV_NAME_RE.match(key):
        return False
    return key in SESSION_ENV_KEYS or key.startswith(SESSION_ENV_PREFIXES)


# Fields added by the epic-20 migration. A legacy handle has none of them; the
# accessors below supply the documented defaults instead of rewriting the file.
HANDLE_FIELDS_ADDED_20_01 = (
    "provider",
    "activity_path",
    "result_path",
    "process_pid",
    "exit_code",
    "failure",
)


def handle_provider(handle: dict[str, Any] | None) -> str:
    """Return a handle's provider, defaulting to ``claude``.

    Cross-task invariant 2: **a handle with no ``provider`` key is a Claude
    handle.** Same for an empty / non-string value (a corrupted field must not
    make a legacy Claude session unreadable). Any other non-empty string is
    returned verbatim (lower-cased) so an unknown future provider is never
    mistaken for Claude by :func:`is_claude_handle`.
    """
    if not isinstance(handle, dict):
        return PROVIDER_CLAUDE
    raw = handle.get("provider")
    if not isinstance(raw, str) or not raw.strip():
        return PROVIDER_CLAUDE
    return raw.strip().lower()


def is_claude_handle(handle: dict[str, Any] | None) -> bool:
    """True iff *handle* is a Claude handle (legacy no-provider handles included)."""
    return handle_provider(handle) == PROVIDER_CLAUDE


def is_codex_handle(handle: dict[str, Any] | None) -> bool:
    """True iff *handle* is a Codex handle."""
    return handle_provider(handle) == PROVIDER_CODEX


def handle_activity_path(handle: dict[str, Any] | None) -> str | None:
    """The path whose mtime is this handle's activity clock.

    Claude: the transcript. Codex: the ``codex exec --json`` event artifact.
    Legacy Claude handles have no ``activity_path``, so ``transcript_path`` is
    the fallback — that is what makes legacy and migrated Claude handles derive
    identical results.
    """
    if not isinstance(handle, dict):
        return None
    for key in ("activity_path", "transcript_path"):
        value = handle.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def upgrade_handle(handle: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *handle* with every :data:`HANDLE_FIELDS` key present.

    Pure (the input is not mutated) and non-destructive: it only fills in the
    epic-20 defaults for a legacy handle — ``provider="claude"``,
    ``activity_path=transcript_path``, everything else ``None``. Unknown extra
    keys are preserved so a newer writer's fields survive an older reader.

    This is a read-side normalizer; nothing rewrites handle files on disk just
    to migrate them.
    """
    upgraded = dict(handle)
    upgraded["provider"] = handle_provider(handle)
    if not upgraded.get("activity_path"):
        upgraded["activity_path"] = handle_activity_path(handle)
    for key in ("result_path", "process_pid", "exit_code", "failure"):
        upgraded.setdefault(key, None)
    upgraded.setdefault("attempt", 1)
    upgraded.setdefault("stopped_at", None)
    for key in HANDLE_FIELDS_ADDED_50_01:
        upgraded.setdefault(key, None)
    return upgraded


def handle_path(name: str) -> Path:
    """Path to a tracked session's handle JSON."""
    return SPAWN_DIR / f"{name}.json"


def iso_now() -> str:
    """Current wall-clock time as an ISO-8601 string (UTC)."""
    return datetime.now(timezone.utc).isoformat()


def mint_uuid() -> str:
    """Mint a fresh UUID4 string.

    The minted ``--session-id`` MUST be a valid UUID — Claude 2.1.185 rejects a
    non-UUID at startup ("Invalid session ID. Must be a valid UUID.").
    """
    return str(uuid.uuid4())


def read_handle(name: str) -> dict[str, Any] | None:
    """Read a tracked session's handle, or None if missing/malformed."""
    path = handle_path(name)
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def delete_handle(name: str) -> None:
    """Delete a tracked session's handle JSON from the registry (fail-soft).

    Called by ``amux-spawn rm`` after the amux session has been torn down.
    Silently ignores a missing file (idempotent).
    """
    try:
        handle_path(name).unlink()
    except OSError:
        pass


def write_handle(name: str, handle: dict[str, Any]) -> None:
    """Atomically write a handle (tmp file + rename) into the registry.

    Atomic everywhere (architecture s6.0): write to a temp file in the same dir
    then ``os.replace`` so a concurrent reader never sees a partial file.
    """
    SPAWN_DIR.mkdir(parents=True, exist_ok=True)
    path = handle_path(name)
    fd, tmp = tempfile.mkstemp(dir=str(SPAWN_DIR), prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(handle, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def new_handle(
    *,
    name: str,
    session_id: str | None,
    run_id: str,
    abs_dir: str,
    transcript_path: str | None,
    stuck_after_s: int,
    provider: str = PROVIDER_CLAUDE,
    activity_path: str | None = None,
    result_path: str | None = None,
    process_pid: int | None = None,
    attempt: int = 1,
    profile: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    pinned_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a fresh handle in state ``spawning`` (architecture s6.0 + s3).

    10-01 creates the handle in ``spawning`` with ``stuck_after_s`` persisted so
    10-03 can read it. ``mtime_at_stop`` is None until the first ``Stop``
    (10-02); its absence keeps the session ``active`` until then (s6.1 step 2).

    Epic 20: ``provider`` defaults to ``claude`` (cross-task invariant 1) and
    ``activity_path`` defaults to ``transcript_path`` — so a Claude handle
    written by this constructor derives exactly like a legacy one.
    ``exit_code``/``failure`` start as ``None``: they are only known once a
    bounded Codex process has finished.

    A **Codex** handle passes ``session_id=None`` and ``transcript_path=None``:
    at launch time there is no Codex thread id yet (it arrives in the first
    ``thread.started`` event, captured by amux into ``<name>.meta.json``) and
    there is no Claude transcript to guess at. Inventing either would create a
    fake identity, so both stay ``None`` until real evidence exists. Task 20-04's
    resume path is the one writer that later fills ``session_id`` with the
    captured id (validated against ``meta.json``) and bumps ``attempt``.

    Epic 50: ``profile`` / ``model`` / ``effort`` / ``pinned_env`` record what
    a Claude resume must restore (see the :data:`HANDLE_FIELDS` comment); all
    default to ``None``. ``pinned_env`` is copied, so the caller's dict is not
    aliased into the handle.
    """
    now = iso_now()
    return {
        "name": name,
        "provider": provider,
        "session_id": session_id,
        "run_id": run_id,
        "dir": abs_dir,
        "transcript_path": transcript_path,
        "activity_path": activity_path or transcript_path or None,
        "result_path": result_path,
        "process_pid": process_pid,
        "exit_code": None,
        "failure": None,
        "attempt": attempt,
        "stuck_after_s": stuck_after_s,
        "state": "spawning",
        "last_state": None,
        "last_message": None,
        "background_tasks": [],
        "permission_pending": False,
        "mtime_at_stop": None,
        "stopped_at": None,
        "profile": profile,
        "model": model,
        "effort": effort,
        "pinned_env": dict(pinned_env) if pinned_env else None,
        "created_at": now,
        "updated_at": now,
    }


# ── Codex bounded-run artifacts (epic-20 architecture s3) ────────────────────
#
# A bounded Codex worker publishes its evidence to files, not to a terminal:
# the ``codex exec --json`` event stream and the ``--output-last-message``
# result. amux owns writing them (plus the sibling ``.err`` / ``.rc``); this
# repository owns *where* they live and *who* may read them:
#
#   ~/.amux/spawn/<name>.events.jsonl        JSONL event stream (append-only)
#   ~/.amux/spawn/<name>.events.jsonl.err    codex stderr        (amux)
#   ~/.amux/spawn/<name>.events.jsonl.rc     exit status         (amux)
#   ~/.amux/spawn/<name>.result.md           final assistant message
#
# They sit in the existing spawn registry keyed by the session name (never a
# separate registry), and they are created here — before the pane exists — with
# mode 0600, so the mode never depends on amux's or the pane's umask. The
# ``.jsonl`` / ``.md`` extensions cannot collide with the ``*.json`` handle glob
# used by :func:`live_tracked_count` / :func:`list_handles`.

CODEX_EVENT_SUFFIX = ".events.jsonl"
CODEX_RESULT_SUFFIX = ".result.md"

# Mode for every artifact this repository allocates (architecture s3).
ARTIFACT_MODE = 0o600

# How many name variants ``allocate_codex_artifacts`` will try before giving up.
MAX_ARTIFACT_ALLOC_TRIES = 100


def codex_artifact_paths(name: str, seq: int = 1) -> tuple[str, str]:
    """The ``(event_log, result)`` pair for *name* at collision sequence *seq*.

    ``seq <= 1`` is the primary, session-name-keyed pair; higher sequences are
    the collision escape hatch (see :func:`allocate_codex_artifacts`).
    """
    stem = name if seq <= 1 else f"{name}.{seq}"
    return (
        str(SPAWN_DIR / f"{stem}{CODEX_EVENT_SUFFIX}"),
        str(SPAWN_DIR / f"{stem}{CODEX_RESULT_SUFFIX}"),
    )


def codex_artifact_siblings(event_path: str, result_path: str | None) -> tuple[str, ...]:
    """Every file a bounded run owns for one ``(event_log, result)`` pair."""
    paths = [event_path, f"{event_path}.err", f"{event_path}.rc"]
    if result_path:
        paths.append(result_path)
    return tuple(paths)


def allocate_codex_artifacts(name: str) -> tuple[str, str]:
    """Create a fresh, collision-free ``(event_log, result)`` pair, mode 0600.

    Called under the spawn lock. Collision-safety is two-layered:

    1. the whole four-file set for a candidate stem must be absent — amux
       *appends* to the event log and the ``.err`` sibling, so reusing a stem
       left behind by an earlier session would silently mix two runs' evidence
       into one artifact;
    2. the two files this function owns are created with ``O_CREAT | O_EXCL``,
       so two processes racing on the same stem cannot both win.

    On a collision the next sequence (``<name>.2.…``) is tried. The handle
    records whichever pair was actually allocated, so callers never recompute
    the path from the name.

    ``os.open``'s mode argument is masked by the process umask, so the mode is
    re-asserted with ``chmod``: 0600 is a requirement, not a default.

    Raises ``OSError`` if no free pair can be allocated.
    """
    SPAWN_DIR.mkdir(parents=True, exist_ok=True)
    for seq in range(1, MAX_ARTIFACT_ALLOC_TRIES + 1):
        event_path, result_path = codex_artifact_paths(name, seq)
        if any(os.path.lexists(p)
               for p in codex_artifact_siblings(event_path, result_path)):
            continue
        created: list[str] = []
        try:
            for path in (event_path, result_path):
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, ARTIFACT_MODE)
                os.close(fd)
                created.append(path)
                os.chmod(path, ARTIFACT_MODE)
        except FileExistsError:
            for path in created:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        return event_path, result_path
    raise OSError(
        f"could not allocate a free Codex artifact pair for '{name}' in "
        f"{SPAWN_DIR} after {MAX_ARTIFACT_ALLOC_TRIES} attempts"
    )


def remove_codex_artifacts(event_path: str | None, result_path: str | None) -> None:
    """Delete a bounded run's artifacts and every amux-owned sibling (fail-soft).

    Used by the launcher's rollback path: an artifact set whose session never
    started must not linger and shadow the next spawn under the same name.
    """
    if not event_path:
        if result_path:
            try:
                os.unlink(result_path)
            except OSError:
                pass
        return
    for path in codex_artifact_siblings(event_path, result_path):
        try:
            os.unlink(path)
        except OSError:
            pass


# ── Codex thread identity (epic-20 task 20-04) ───────────────────────────────
#
# The authoritative Codex thread id of a session lives in amux's
# ``~/.amux/sessions/<name>.meta.json`` under ``codex_session_id``: amux's launch
# wrapper captures it from the first ``thread.started`` event as it arrives and
# merges it there (``docs/codex-provider.md`` §5). Resume MUST use exactly that
# captured id — never a minted, guessed or placeholder one — and refuses to
# launch without it (BRD §4.3: a missing/malformed id never falls back to a
# fresh, unrelated thread; Codex itself would silently start one and exit 0).

#: The meta.json key amux (and its dashboard) use for the captured thread id.
CODEX_THREAD_KEY = "codex_session_id"


def meta_path(name: str) -> Path:
    """Path to amux's ``<name>.meta.json`` session metadata file."""
    return AMUX_SESSIONS_DIR / f"{name}.meta.json"


def read_codex_thread_id(name: str) -> str | None:
    """The captured Codex thread id from amux's ``<name>.meta.json``, or None.

    Fail-soft like every reader here: a missing, unreadable or malformed meta
    file, or a missing/empty/non-string key, all return None. Callers treat
    None as "no captured id" and fail closed.
    """
    try:
        with open(meta_path(name)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(CODEX_THREAD_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


#: The meta.json keys amux's Claude path uses (E4): the minted session id and
#: whether the first start has consumed it. With ``started`` true, ``amux
#: start`` appends ``--resume <claude_session_id>`` to the claude argv itself.
CLAUDE_SESSION_KEY = "claude_session_id"
CLAUDE_STARTED_KEY = "started"


def read_claude_session_meta(name: str) -> tuple[str | None, bool]:
    """``(claude_session_id, started)`` from amux's ``<name>.meta.json``.

    Fail-soft: a missing or malformed file, or a missing/empty id, yields
    ``(None, False)`` / ``(None, started)``. ``started`` is True only for the
    JSON boolean ``true`` amux's ``meta_set`` writes.
    """
    try:
        with open(meta_path(name)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None, False
    if not isinstance(data, dict):
        return None, False
    value = data.get(CLAUDE_SESSION_KEY)
    sid = value.strip() if isinstance(value, str) and value.strip() else None
    return sid, data.get(CLAUDE_STARTED_KEY) is True


# Same shape amux's ``_is_uuid`` enforces pre-launch: a non-UUID resume id is
# treated by Codex as a thread NAME and silently starts a brand-new thread.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_uuid_string(value: str | None) -> bool:
    """True iff *value* is a canonical UUID string (the amux resume guard)."""
    if not isinstance(value, str):
        return False
    return _UUID_RE.match(value.strip()) is not None


# ── Fork-bomb cap ─────────────────────────────────────────────────────────────

def max_sessions() -> int:
    """Per-workspace concurrent-tracked-session cap (env-overridable)."""
    raw = os.environ.get("AMUX_SPAWN_MAX_SESSIONS")
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_SESSIONS


def live_tracked_count(abs_dir: str) -> int:
    """Count live tracked sessions in a workspace (keyed on absolute CC_DIR).

    Counts only handles whose ``dir`` matches ``abs_dir`` AND whose tmux session
    is alive (``tmux has-session`` true). Dead handles linger (no auto-cleanup,
    D-Cleanup) and are filtered out here. Plain human sessions have no handle, so
    they never count (architecture s8 / FR9).
    """
    if not SPAWN_DIR.is_dir():
        return 0
    target = os.path.abspath(abs_dir)
    count = 0
    for entry in SPAWN_DIR.glob("*.json"):
        try:
            with open(entry) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if os.path.abspath(str(data.get("dir", ""))) != target:
            continue
        if tmux_has_session(str(data.get("name", ""))):
            count += 1
    return count


# ── Handle enumeration (10-03 reads) ──────────────────────────────────────────

def list_handles() -> list[dict[str, Any]]:
    """Return every parseable handle in the registry (no filtering, no cleanup).

    Fail-soft: skips unreadable/malformed files. The registry accumulates dead
    handles (no auto-cleanup, D-Cleanup) — callers filter by ``dir`` / ``run_id``
    and mark liveness via ``tmux has-session``.
    """
    handles: list[dict[str, Any]] = []
    if not SPAWN_DIR.is_dir():
        return handles
    for entry in sorted(SPAWN_DIR.glob("*.json")):
        try:
            with open(entry) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            handles.append(data)
    return handles


# ── Transcript tail parsing (open-turn detection + in-flight tool) ────────────
#
# Shared by 10-03 (status reads) and 10-04 (supervise). The transcript is a JSONL
# file; each line is one event with a ``type`` (``user`` / ``assistant`` / ...)
# and a ``message`` dict carrying ``role`` + ``content`` (string or list of typed
# blocks: ``text`` / ``thinking`` / ``tool_use`` / ``tool_result``). All readers
# here are fail-soft: a missing/unreadable transcript yields the empty / None
# result, never an exception.

# How many lines from the transcript tail to scan for open-turn / in-flight-tool
# detection. Bounded so a huge transcript is cheap to read.
TRANSCRIPT_TAIL_LINES = 400


def read_transcript_tail(transcript_path: str | None, max_lines: int = TRANSCRIPT_TAIL_LINES) -> list[dict[str, Any]]:
    """Return up to ``max_lines`` parsed JSON entries from the transcript tail.

    Fail-soft: returns ``[]`` if the file is missing/unreadable. Malformed lines
    are skipped individually.
    """
    if not transcript_path:
        return []
    try:
        with open(transcript_path) as f:
            lines = f.readlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines[-max_lines:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


# Bytes read from the end of a transcript by the epic-50 measurement helpers
# (``last_assistant_entry``, ``compaction_boundaries``). Bounded so a huge
# transcript is cheap, and in bytes (not lines) so the read stays bounded when a
# single tool result is enormous.
MEASURE_TAIL_BYTES = 1024 * 1024


def _tail_entries(transcript_path: str | None, limit: int = MEASURE_TAIL_BYTES) -> list[dict[str, Any]]:
    """Parsed JSON entries from the last ``limit`` bytes of a transcript, oldest first.

    Fail-soft: ``[]`` on a missing/unreadable file; malformed lines and a
    mid-line start are skipped.
    """
    if not transcript_path:
        return []
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            chunk = f.read()
    except (OSError, ValueError):
        return []
    if size > limit:
        _, _, chunk = chunk.partition(b"\n")
    entries: list[dict[str, Any]] = []
    for line in chunk.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def transcript_tail_first_epoch(transcript_path: str | None) -> float | None:
    """Epoch of the earliest timestamped entry in the tail :func:`_tail_entries` reads, else None.

    How far back a tail-based reading can see: a send older than this may have
    been cut off by the tail limit (epic driver, delivery "provably absent").
    """
    stamps = [epoch_of(e.get("timestamp")) for e in _tail_entries(transcript_path)]
    stamps = [t for t in stamps if t is not None]
    return min(stamps) if stamps else None


def _epoch_of(value: Any) -> float | None:
    """Private alias kept for this module's call sites; see :func:`epoch_of`."""
    return epoch_of(value)


def epoch_of(value: Any) -> float | None:
    """Epoch seconds of an ISO-8601 string, a number, or a datetime; else None.

    Public: the epic driver's ``from_iso`` (``epic_driver_lib``) reads state
    timestamps through it (architecture §17: one parser, no private imports).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def last_assistant_entry(transcript_path: str | None, since: Any = None) -> dict[str, Any] | None:
    """The newest assistant entry as ``{timestamp, model, error, is_api_error, text}``.

    With ``since`` (ISO string, epoch number or datetime) it is instead the first
    assistant entry at or after that time (entries without a parseable timestamp
    are skipped then). ``error`` is the entry's ``error`` field (``"rate_limit"``)
    or None; ``is_api_error`` is its ``isApiErrorMessage``; ``text`` joins the
    message's text blocks. Bounded tail read, fail-soft: None when nothing matches.
    """
    since_epoch = _epoch_of(since) if since is not None else None
    if since is not None and since_epoch is None:
        return None
    chosen: dict[str, Any] | None = None
    for entry in _tail_entries(transcript_path):
        if entry.get("type") != "assistant":
            continue
        if since_epoch is not None:
            ts = _epoch_of(entry.get("timestamp"))
            if ts is None or ts < since_epoch:
                continue
            chosen = entry
            break
        chosen = entry
    if chosen is None:
        return None
    return _summarise_assistant(chosen)


def _summarise_assistant(entry: dict[str, Any]) -> dict[str, Any]:
    """``{timestamp, model, error, is_api_error, text}`` of one assistant entry."""
    message = entry.get("message")
    message = message if isinstance(message, dict) else {}
    text = "".join(
        b.get("text", "") for b in _content_blocks(message)
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    )
    error = entry.get("error")
    return {
        "timestamp": entry.get("timestamp"),
        "model": message.get("model"),
        "error": error if isinstance(error, str) and error else None,
        "is_api_error": bool(entry.get("isApiErrorMessage")),
        "text": text,
    }


def assistant_entries(transcript_path: str | None, since: Any = None) -> list[dict[str, Any]]:
    """Every main-agent assistant entry of the bounded tail, oldest first (epic 50, 50-05).

    Each is the :func:`last_assistant_entry` shape ``{timestamp, model, error,
    is_api_error, text}``. Sidechain entries are skipped. With ``since`` only
    entries at or after that time (entries without a parseable timestamp are
    skipped then). Fail-soft: ``[]`` on any problem.
    """
    since_epoch = _epoch_of(since) if since is not None else None
    if since is not None and since_epoch is None:
        return []
    out: list[dict[str, Any]] = []
    for entry in _tail_entries(transcript_path):
        if entry.get("type") != "assistant" or entry.get("isSidechain") is True:
            continue
        if since_epoch is not None:
            ts = _epoch_of(entry.get("timestamp"))
            if ts is None or ts < since_epoch:
                continue
        out.append(_summarise_assistant(entry))
    return out


def user_prompt_entries(transcript_path: str | None, since: Any = None) -> list[dict[str, Any]]:
    """Genuine user prompts of the bounded tail as ``{timestamp, text}``, oldest first (50-05).

    A prompt is a real user turn (:func:`_is_real_user_turn`: not a tool result,
    not a meta or sidechain entry, not a background-task notification); ``text``
    joins its text blocks. With ``since`` only prompts at or after that time.
    Fail-soft: ``[]`` on any problem.
    """
    return _prompt_records(_tail_entries(transcript_path), since)


def user_prompt_entries_containing(transcript_path: str | None, needle: str,
                                   since: Any = None) -> list[dict[str, Any]]:
    """Like :func:`user_prompt_entries`, over the WHOLE transcript, keeping only lines that contain ``needle``.

    For a prompt older than the bounded tail: a worker's seed prompt is its first
    line, and a busy worker's transcript outgrows the tail within one tick. The
    file is streamed and ``needle`` is a byte pre-filter, so only matching lines
    are parsed. Fail-soft: ``[]`` on any problem.
    """
    if not transcript_path or not needle:
        return []
    raw = needle.encode("utf-8")
    entries: list[dict[str, Any]] = []
    try:
        with open(transcript_path, "rb") as f:
            for line in f:
                if raw not in line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    entries.append(obj)
    except (OSError, ValueError):
        return []
    return _prompt_records(entries, since)


def _prompt_records(entries: list[dict[str, Any]], since: Any) -> list[dict[str, Any]]:
    since_epoch = _epoch_of(since) if since is not None else None
    if since is not None and since_epoch is None:
        return []
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not _is_real_user_turn(entry):
            continue
        if since_epoch is not None:
            ts = _epoch_of(entry.get("timestamp"))
            if ts is None or ts < since_epoch:
                continue
        text = "\n".join(
            str(b.get("text", "")) for b in _content_blocks(entry.get("message"))
            if isinstance(b, dict) and b.get("type") == "text"
        )
        out.append({"timestamp": entry.get("timestamp"), "text": text})
    return out


def compaction_boundaries(transcript_path: str | None, since: Any = None) -> list[dict[str, Any]]:
    """Compaction boundaries as ``{timestamp, trigger, pre_tokens, post_tokens}``, oldest first.

    Entries ``{"type": "system", "subtype": "compact_boundary"}``; the numbers come
    from ``compactMetadata`` (None when absent). With ``since`` only boundaries at
    or after that time. Bounded tail read, fail-soft: ``[]`` on any problem.
    """
    since_epoch = _epoch_of(since) if since is not None else None
    if since is not None and since_epoch is None:
        return []
    found: list[dict[str, Any]] = []
    for entry in _tail_entries(transcript_path):
        if entry.get("type") != "system" or entry.get("subtype") != "compact_boundary":
            continue
        if since_epoch is not None:
            ts = _epoch_of(entry.get("timestamp"))
            if ts is None or ts < since_epoch:
                continue
        meta = entry.get("compactMetadata")
        meta = meta if isinstance(meta, dict) else {}
        found.append({
            "timestamp": entry.get("timestamp"),
            "trigger": meta.get("trigger"),
            "pre_tokens": meta.get("preTokens"),
            "post_tokens": meta.get("postTokens"),
        })
    return found


def _content_blocks(message: Any) -> list[Any]:
    """Return a message's content as a list of blocks (wrapping a bare string)."""
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return []


def _is_real_user_turn(entry: dict[str, Any]) -> bool:
    """True iff ``entry`` is a genuine *user* turn that opens work.

    A real user turn carries user-authored text or a real prompt — it is NOT a
    tool_result delivery (that rides on a ``user`` entry too) and NOT a synthetic
    background-completion notification injected by the harness (``isMeta`` / a
    ``task-notification`` payload). Those do not constitute an open turn.
    """
    if entry.get("type") != "user":
        return False
    if entry.get("isMeta") is True:
        return False
    if entry.get("isSidechain") is True:
        return False
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    blocks = _content_blocks(message)
    if not blocks:
        return False
    # A user entry that carries ONLY tool_result blocks is the harness delivering
    # results, not a new human/agent turn.
    saw_text = False
    for block in blocks:
        if not isinstance(block, dict):
            # A bare string already became a {"type":"text"} block above.
            saw_text = True
            continue
        btype = block.get("type")
        if btype == "tool_result":
            continue
        if btype == "text":
            text = str(block.get("text", "")).strip()
            if not text:
                continue
            # Background-completion notifications arrive as user text containing a
            # <task-notification> / task-id payload; those are NOT an open turn.
            low = text.lower()
            if "task-notification" in low or "<task-id>" in low:
                continue
            saw_text = True
        else:
            # Any other content block (e.g. image) counts as authored input.
            saw_text = True
    return saw_text


def _collect_tool_use_ids(blocks: list[Any]) -> list[tuple[str, str]]:
    """Return ``(tool_use_id, tool_name)`` for every ``tool_use`` block."""
    out: list[tuple[str, str]] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tid = block.get("id")
            if isinstance(tid, str) and tid:
                out.append((tid, str(block.get("name", "")) or "tool"))
    return out


def _collect_tool_result_ids(blocks: list[Any]) -> set[str]:
    """Return the set of ``tool_use_id``s answered by ``tool_result`` blocks."""
    ids: set[str] = set()
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            rid = block.get("tool_use_id")
            if isinstance(rid, str) and rid:
                ids.add(rid)
    return ids


def _last_assistant_text_index(entries: list[dict[str, Any]]) -> int:
    """Index of the last main-agent assistant message carrying real *text*.

    That is the point the last ``Stop`` fired (Stop records
    ``last_assistant_message``). An open turn must be NEWER than this — work that
    came before it already ended in that ``Stop``. Returns -1 if none found (no
    Stop boundary in the tail, so the whole tail is "after").
    """
    for i in range(len(entries) - 1, -1, -1):
        entry = entries[i]
        if entry.get("type") != "assistant" or entry.get("isSidechain") is True:
            continue
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for block in _content_blocks(message):
            if isinstance(block, dict) and block.get("type") == "text" \
                    and str(block.get("text", "")).strip():
                return i
    return -1


def detect_open_turn(transcript_path: str | None, max_lines: int = TRANSCRIPT_TAIL_LINES) -> bool:
    """True iff the transcript tail shows an OPEN TURN (architecture §6 step 2).

    An open turn = a **user message** (genuine, not a tool_result delivery and not
    a background-completion notification) **or** a ``tool_use`` with no matching
    ``tool_result`` — **newer than the last ``Stop``'s assistant message**. Work
    before that boundary already ended in that ``Stop``; a lone background-completion
    notification does NOT count (else an idle session would false-flip to
    running/stuck).

    The caller gates this with ``current_mtime > mtime_at_stop`` (same fs clock) so
    a stable idle transcript is never even parsed.
    """
    entries = read_transcript_tail(transcript_path, max_lines)
    if not entries:
        return False

    # Only consider entries AFTER the last Stop boundary (last assistant text). A
    # dangling tool_use itself has no text block, so the gated/in-flight tool stays
    # in this window; a finished turn's user-msg+assistant-text sit before it.
    boundary = _last_assistant_text_index(entries)
    after = entries[boundary + 1:]
    if not after:
        return False

    # 1) A genuine user turn after the boundary = open turn (re-activation via
    #    `amux send` appends exactly such a user message after the last Stop).
    for entry in after:
        if _is_real_user_turn(entry):
            return True

    # 2) A tool_use with no matching tool_result after the boundary = an in-flight
    #    foreground tool (incl. a permission-gated tool that never returned).
    pending_tool_ids: set[str] = set()
    for entry in after:
        message = entry.get("message")
        blocks = _content_blocks(message)
        if entry.get("type") == "assistant":
            for tid, _name in _collect_tool_use_ids(blocks):
                pending_tool_ids.add(tid)
        for rid in _collect_tool_result_ids(blocks):
            pending_tool_ids.discard(rid)
    return bool(pending_tool_ids)


def inflight_foreground_tool(transcript_path: str | None, max_lines: int = TRANSCRIPT_TAIL_LINES) -> dict[str, Any] | None:
    """Return the last in-flight foreground ``tool_use`` (no matching result), or None.

    Shape: ``{tool, command, tool_use_id, timestamp}``. ``command`` is best-effort
    from the tool input (Bash ``command``, file ``file_path``, else None).
    ``timestamp`` is the tool_use entry's own timestamp (or None), which the epic
    driver ages for its open-prompt rule (epic 50, 50-05). Reason-context pairs
    this with the frozen transcript mtime (age) at the call site.

    Like :func:`detect_open_turn`, only entries AFTER the last main-agent
    assistant-text boundary (the last ``Stop``) are scanned.  This avoids a
    false "foreground tool" when the 400-line tail window cuts a
    tool_use/result pair at the seam — result scrolled out but the tool_use
    is still present.  (This function is reason-context only; state derivation
    uses :func:`detect_open_turn`, which is already boundary-aware.)
    """
    entries = read_transcript_tail(transcript_path, max_lines)
    if not entries:
        return None

    # Mirror detect_open_turn: only consider entries after the last Stop
    # boundary (last main-agent assistant text).  boundary == -1 means no
    # prior Stop in the tail, so after == entries (the whole tail is "after").
    boundary = _last_assistant_text_index(entries)
    after = entries[boundary + 1:]
    if not after:
        return None

    results: set[str] = set()
    uses: list[tuple[dict[str, Any], Any]] = []
    for entry in after:
        message = entry.get("message")
        blocks = _content_blocks(message)
        if entry.get("type") == "assistant":
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tid = block.get("id")
                    if isinstance(tid, str) and tid:
                        uses.append((block, entry.get("timestamp")))
        results |= _collect_tool_result_ids(blocks)

    for block, timestamp in reversed(uses):
        tid = block.get("id")
        if tid in results:
            continue
        tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
        command = None
        if isinstance(tool_input, dict):
            command = tool_input.get("command") or tool_input.get("file_path")
        return {
            "tool": str(block.get("name", "")) or "tool",
            "command": str(command) if command is not None else None,
            "tool_use_id": tid,
            "timestamp": timestamp if isinstance(timestamp, str) else None,
        }
    return None


# ── Harness background-task output files (reason-context) ──────────────────────

def session_tasks_dir(transcript_path: str | None) -> Path | None:
    """The per-session harness tasks dir (sibling of the transcript): ``.../tasks``.

    Background Bash/Agent output files live there (e.g. ``tasks/<id>.output``).
    Returns None if there is no transcript path.
    """
    if not transcript_path:
        return None
    return Path(transcript_path).parent / "tasks"


def read_task_output_tail(tasks_dir: Path | None, task_id: str, max_lines: int = 20) -> dict[str, Any] | None:
    """Best-effort read of a background task's output file.

    Looks for ``<tasks_dir>/<task_id>.output`` (and a ``.log`` fallback). Returns
    ``{output_file, tail, mtime}`` with a BOUNDED tail, or None if no file is
    found / readable. Fail-soft.
    """
    if tasks_dir is None or not task_id:
        return None
    candidates = [tasks_dir / f"{task_id}.output", tasks_dir / f"{task_id}.log"]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            with open(path, errors="replace") as f:
                lines = f.readlines()
            tail = "".join(lines[-max_lines:]).rstrip("\n")
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        return {"output_file": str(path), "tail": tail, "mtime": mtime}
    return None


# ── Profile loader (epic 13, task 13-01) ─────────────────────────────────────
#
# Reads ``~/.claude/profiles.toml``, resolves ``${var}`` interpolation from
# ``[vars]``, merges ``[all-profiles]`` with per-profile env vars, and returns
# clean dicts.  All functions are pure (no side effects, no os.environ mutation).

PROFILES_TOML = CLAUDE_DIR / "profiles.toml"

# Matches either the escape sequence ``$${`` (-> literal ``${``) or a var ref
# ``${name}`` (-> value from [vars]).  Single compiled pattern for one-pass
# substitution without recursion.
_VAR_PATTERN = re.compile(r"\$\$\{|\$\{(\w+)\}")


def _interpolate_value(value: str, vars_: dict[str, str], context: str = "") -> str:
    """Substitute ``${name}`` refs from *vars_* in *value*.

    - ``$${`` -> literal ``${`` (escape).
    - ``${name}`` -> ``vars_[name]``; raises ``ValueError`` on undefined names.
    - One-pass, non-recursive: a var's own value is never re-expanded.
    """
    def _replace(m: re.Match) -> str:
        if m.group(0) == "$${":
            return "${"
        name = m.group(1)
        if name not in vars_:
            suffix = f" in {context}" if context else ""
            raise ValueError(f"Undefined variable ${{{name}}}{suffix}")
        return vars_[name]

    return _VAR_PATTERN.sub(_replace, value)


def _interpolate_section(
    section: dict[str, str],
    vars_: dict[str, str],
    context: str = "",
) -> dict[str, str]:
    """Return a new dict with all values interpolated from *vars_*."""
    return {
        k: _interpolate_value(v, vars_, context=f"{context}.{k}" if context else k)
        for k, v in section.items()
    }


def load_profiles(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Parse the profiles TOML and return resolved env dicts for all profiles.

    Returns ``{profile_name: {ENV_VAR: resolved_value}}``.  Each profile's dict
    is the merged result: ``[all-profiles]`` globals with ``[profile.X]``
    overrides applied, all ``${var}`` refs resolved from ``[vars]``.

    Returns an empty dict if the file does not exist (profiles are opt-in).
    Raises ``ValueError`` on undefined ``${var}`` references.
    """
    toml_path = Path(path) if path is not None else PROFILES_TOML
    if not toml_path.exists():
        return {}

    with open(toml_path, "rb") as f:
        raw = tomllib.load(f)

    vars_: dict[str, str] = {k: str(v) for k, v in raw.get("vars", {}).items()}
    all_profiles_raw: dict[str, str] = {
        k: str(v) for k, v in raw.get("all-profiles", {}).items()
    }
    profiles_raw: dict[str, dict[str, str]] = {
        name: {k: str(v) for k, v in section.items()}
        for name, section in raw.get("profile", {}).items()
        if isinstance(section, dict)
    }

    # Interpolate [all-profiles] values using [vars].
    all_profiles = _interpolate_section(all_profiles_raw, vars_, context="all-profiles")

    # Build each profile: [all-profiles] merged with per-profile overrides.
    result: dict[str, dict[str, str]] = {}
    for name, per_profile_raw in profiles_raw.items():
        per_profile = _interpolate_section(
            per_profile_raw, vars_, context=f"profile.{name}"
        )
        result[name] = {**all_profiles, **per_profile}

    return result


def resolve_profile(name: str, path: str | Path | None = None) -> dict[str, str]:
    """Return merged env vars for a single profile *name*.

    Raises ``ValueError`` if *name* is not present in the profiles file.
    """
    profiles = load_profiles(path)
    if name not in profiles:
        raise ValueError(f"Unknown profile: {name!r}")
    return profiles[name]


# ── Expected model (epic 50, architecture §13.2) ─────────────────────────────

#: The tier aliases Claude Code resolves through ``ANTHROPIC_DEFAULT_<ALIAS>_MODEL``.
MODEL_ALIASES = ("opus", "sonnet", "haiku", "fable")


def _alias_base(model: str) -> str:
    """``model`` lower-cased, without a trailing ``[...]`` context suffix."""
    return model.strip().split("[", 1)[0].lower()


def expected_model_id(model: str | None, profile_env: dict[str, str] | None) -> str | None:
    """The model id a session spawned with ``--model <model>`` should report.

    - an alias (``opus``, ``sonnet``, ``haiku``, ``fable``; case-insensitive,
      optionally with a context suffix such as ``opus[1m]``) maps through ``profile_env["ANTHROPIC_DEFAULT_<ALIAS>_MODEL"]`` when the
      profile sets it (``profile.claude`` maps ``fable`` to ``claude-opus-5-5``);
    - an alias with no mapping returns ``None``: the harness resolves it, so
      only a family match is possible (see :func:`model_matches`);
    - anything else is a full model id and is returned as given;
    - no model returns ``None``.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    value = model.strip()
    alias = _alias_base(value)
    if alias in MODEL_ALIASES:
        mapped = (profile_env or {}).get(f"ANTHROPIC_DEFAULT_{alias.upper()}_MODEL")
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip()
        return None
    return value


def model_matches(expected: str | None, alias: str | None, observed: str | None) -> bool:
    """Does the *observed* assistant model satisfy the expectation?

    Exact comparison when *expected* (a full id) is known; otherwise the
    *alias* (without a ``[...]`` context suffix) must be a substring of the
    observed id (``opus`` in ``claude-opus-4-6``), case-insensitively. Nothing
    observed, or nothing to compare against, is not a match.
    """
    if not isinstance(observed, str) or not observed.strip():
        return False
    seen = observed.strip()
    if isinstance(expected, str) and expected.strip():
        return seen == expected.strip()
    if isinstance(alias, str) and _alias_base(alias):
        return _alias_base(alias) in seen.lower()
    return False


def profile_names(path: str | Path | None = None) -> list[str]:
    """Sorted list of profile names (for shell completion).

    Returns an empty list if the profiles file does not exist.
    """
    return sorted(load_profiles(path).keys())


def _bash_quote(value: str) -> str:
    """Wrap *value* in double quotes with embedded special chars escaped."""
    escaped = (
        value
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def emit_profile_functions(path: str | Path | None = None) -> str:
    """Return bash source text defining one shell function per profile.

    Each function exports the profile's fully-resolved env vars in a subshell
    and exec's ``claude``.  No amux-spawn integration — use
    :func:`emit_shell_functions` for that.

    Returns an empty string if the profiles file does not exist or has no
    profiles.
    """
    profiles = load_profiles(path)
    if not profiles:
        return ""

    functions: list[str] = []
    for name in sorted(profiles.keys()):
        env = profiles[name]
        export_lines = "\n".join(
            f"        export {key}={_bash_quote(val)}"
            for key, val in sorted(env.items())
        )
        func = (
            f"{name}() {{\n"
            f"    (\n"
            f"{export_lines}\n"
            f'        exec claude "$@"\n'
            f"    )\n"
            f"}}"
        )
        functions.append(func)

    return "\n\n".join(functions) + "\n"


def emit_shell_functions(path: str | Path | None = None) -> str:
    """Return bash source text defining one shell function per profile.

    Each function name equals the profile name.  It checks for ``amux-spawn``
    on PATH: if present, routes through ``amux-spawn spawn --profile <name>``;
    if absent, exports the profile's fully-resolved env vars in a subshell and
    exec's ``claude``.

    Values in the fallback branch are fully resolved (no ``${var}`` references
    -- those are resolved at Python load time, not at bash invocation time).

    Returns an empty string if the profiles file does not exist or has no
    profiles.
    """
    profiles = load_profiles(path)
    if not profiles:
        return ""

    functions: list[str] = []
    for name in sorted(profiles.keys()):
        env = profiles[name]
        export_lines = "\n".join(
            f"            export {key}={_bash_quote(val)}"
            for key, val in sorted(env.items())
        )
        func = (
            f"{name}() {{\n"
            f"    if command -v amux-spawn &>/dev/null; then\n"
            f'        amux-spawn spawn --profile {name} "$@"\n'
            f"    else\n"
            f"        (\n"
            f"{export_lines}\n"
            f'            exec claude "$@"\n'
            f"        )\n"
            f"    fi\n"
            f"}}"
        )
        functions.append(func)

    return "\n\n".join(functions) + "\n"
