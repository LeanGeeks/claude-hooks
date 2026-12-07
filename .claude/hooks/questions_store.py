#!/usr/bin/env python3
"""Queue-file engine for epic 23 — asynchronous agent↔human questions.

The **only** module in the system that reads or writes a workspace question
file (state.md invariant 5).  Both the questions MCP server (23-04) and the
answer listener (23-05) import it, so the on-disk format cannot drift between
the writer and the answerer.

Pure library: no relay, no MCP, no subprocess, no network.  Anchor resolution
is filesystem-only — it reads ``.git`` metadata directly rather than shelling
out to ``git``, so it can neither mutate git state nor block on a subprocess.

The parse contract (architecture.md §3.2), which this module implements
exactly:

1. **Entry** — a heading at the configured level (default ``##``) whose text
   *begins* with a well-formed id token.  Never "contains the id somewhere":
   ``## Q-388 — …after Q-253`` is Q-388's entry and never Q-253's.
2. **Id** — default ``Q-<digits>`` with an optional short alpha suffix
   (``Q-200-ds``); the whole token shape is configurable.  Allocation is
   ``max + 1`` across the queue set **plus** ``answered/``, never first-free.
3. **Status** — a bracketed token on the entry heading whose *first word* is in
   the configured status set; free text after that word is preserved verbatim
   on rewrite (``[resolved 2026-08-13]`` is a ``resolved`` and keeps its date).
4. **Boundary** — an entry ends at the next heading of the same-or-higher
   level, else at EOF.
5. **Ambiguity refuses** — two entry headings for one id return ``conflict``,
   zero return ``not_found``.  Both are normal return values, never exceptions,
   and the store never guesses which of two candidates a human meant.
6. **Non-conforming headings are ignored, never repaired** — a heading that
   does not begin with a well-formed id is not an entry and is left exactly as
   it was found.

Write discipline (architecture.md §3.3): every mutation takes the store lock
(``flock``), reads, modifies in memory, writes a temp file in the same
directory and swaps it into place, then releases.  Never a partial write,
never truncate-then-write.  In a git workspace the lock file lives in the
repository's common git dir, not in the working tree (epic 46 D14).

The lock orders the tools, not a session's editor or a human, who take none
(task 50, hyppie-flow Q-626).  So a write never puts its text over a change
it did not read: it compares the disk with what it read, merges another
writer's change in entry by entry (or refuses with
:class:`ConcurrentEditError`, leaving the other writer's text), and installs
the result with a compare-and-swap built on an atomic exchange, so that an
edit in the last instant is not written over either.  See
:meth:`QuestionsStore._put`.

Epic 46 adds withdrawal, the claims ledger, the "an answer flips only an open
entry" rule and a *capture* overlay — a way to run any mutation without
touching the disk, so ``questions_git`` can have the upstream accept a change
before it is written locally.  The module itself is still pure: no subprocess.

Answer escaping (architecture.md §3.4, state.md invariant 11): answer text is
human free-form from Telegram and lands in a file agents later read *as
instructions*.  It is indented, fenced and per-line guarded so that **no
possible answer text changes how any later parse of that file resolves**.

Public API
----------
load_questions_config  — parse ``[questions]`` out of a workspace roles.toml
resolve_anchor         — the architecture §3.1 ladder; pure, no side effects
open_store             — config + anchor → QuestionsStore, or None when inert
QuestionsStore         — allocate/compose/append, mark_dispatched, apply_answer,
                         withdraw, claim, capture/materialize
escape_answer_text     — the invariant-11 escaper, exposed for tests and tools
parse_entries          — the contract's entry parser, exposed for diagnostics
"""

from __future__ import annotations

import errno
import fcntl
import fnmatch
import logging
import os
import re
import sys
import tempfile
import threading

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # pragma: no cover - exercised only on Python 3.9/3.10
    import tomli as tomllib  # type: ignore[no-redef]

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, NamedTuple, Sequence

import roles_config

logger = logging.getLogger("questions_store")

# ── Defaults (brd §5 — the reference workspace's §5.2 shapes) ─────────────────

DEFAULT_DIR = "docs/questions"
DEFAULT_ANCHOR = "repo"
DEFAULT_NUDGE = "4h,1d,3d,7d*"
DEFAULT_ESCALATE_AFTER = "24h"
DEFAULT_MAX_OPEN = 20
DEFAULT_MIN_INTERVAL_S = 30.0

# Epic 46 — git sync (off unless a workspace asks for it) and the claims ledger.
SYNC_MODES = ("off", "commit", "push")
DEFAULT_SYNC = "off"
DEFAULT_CLAIMS = "claims.md"
DEFAULT_GIT_RETRIES = 5
DEFAULT_GIT_MESSAGE = "chore(questions): {summary}"

# ``[questions.format]`` defaults
DEFAULT_ID = "Q-{n:03d}"
DEFAULT_STATUS: tuple[str, ...] = ("open", "resolved")
#: The status word a withdrawal writes (epic 46 D2).  Always recognised.
DEFAULT_WITHDRAWN = "withdrawn"
DEFAULT_HEADING = "## {id} — {title}  [{status}]{tags}"
DEFAULT_ANSWER_TEMPLATE = (
    "**Answered by:** {answered_by} · {answered_at} · relay #{message_id}\n"
    "\n"
    "{answer}"
)
# Phase 0: a non-queue file shares the reference directory, so the default glob
# is narrower than ``*.md``.  The queue set is the union of this glob with the
# files named in ``[questions.queue]`` (or the flat single file), so a
# greenfield ``questions.md`` is covered without matching the glob.
DEFAULT_GLOB = "for-*.md"
DEFAULT_FILE = "questions.md"

#: Sub-directory scanned for ids in addition to the queue set (rule 2) and used
#: by 23-05's sidecar fallback.
ANSWERED_DIRNAME = "answered"

#: The lock file's name when the queue is **not** in a git work tree — and the
#: legacy location (``<dir>/.lock``) everywhere.  See :meth:`QuestionsStore.lock`.
LOCK_FILENAME = ".lock"
#: The lock file's name inside a repository's common git dir (epic 46 D14).
GIT_LOCK_FILENAME = "claude-questions.lock"

# ── Errors and results ────────────────────────────────────────────────────────


class QuestionsStoreError(Exception):
    """A queue file could not be read or written.

    Raised instead of letting an ``OSError`` / ``UnicodeDecodeError`` escape:
    a corrupt or unreadable file degrades to *this* clear, documented error
    carrying the path and the reason, never to a raw exception from the I/O
    layer (task 23-03 §6).  ``not_found`` and ``conflict`` are **not** errors —
    they are ordinary return values of :class:`ApplyResult`.
    """


class ConcurrentEditError(QuestionsStoreError):
    """A queue file changed under a write, and the two changes cannot be merged.

    Someone who does not take the store lock — a session's editor, a human —
    changed *path* after this write read it, and the change touches the same
    entry this write changes (or removes or creates the file).  The write is
    refused: *path* holds the other writer's text, and this write's change was
    not written to it (task 50).  When two other writers replace the file
    within the same few microseconds, the second one's file is kept beside the
    queue as a dotfile, and *rescued* names it.
    """

    def __init__(self, path: Path, detail: str, rescued: Path | None = None) -> None:
        self.path = Path(path)
        self.detail = detail
        self.rescued = rescued
        super().__init__(detail)

    def __str__(self) -> str:
        if self.rescued is not None and self.rescued.name not in self.detail:
            return f"{self.detail} Another writer's text is saved as {self.rescued.name}."
        return self.detail


class ApplyResult(str, Enum):
    """Outcome of a locate-and-mutate operation (architecture §3.5)."""

    APPLIED = "applied"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    #: The answer was written under the entry but the status was **not**
    #: flipped, because the entry was no longer open (withdrawn, resolved by
    #: hand, superseded …).  A success: the decision is on record (epic 46 D5).
    LATE = "late"
    #: An answer block citing this relay message id is already in the file, so
    #: nothing was written (invariant 3).  A success, but not a fresh apply: the
    #: caller must not apply again, which would duplicate what the first apply
    #: recorded (epic 51 D5).  57-05: no caller finalizes chat text any more —
    #: the relay's eager webhook edit owns the render.
    ALREADY = "already"


class WithdrawOutcome(str, Enum):
    """Outcome of :meth:`QuestionsStore.withdraw` (epic 46 architecture §3.2)."""

    WITHDRAWN = "withdrawn"
    ALREADY_WITHDRAWN = "already_withdrawn"
    NOT_OPEN = "not_open"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


# ── Config ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QuestionsFormat:
    """The overridable half of the parse contract (``[questions.format]``)."""

    id: str = DEFAULT_ID
    status: tuple[str, ...] = DEFAULT_STATUS
    heading: str = DEFAULT_HEADING
    answer_template: str = DEFAULT_ANSWER_TEMPLATE
    glob: str = DEFAULT_GLOB
    withdrawn: str = DEFAULT_WITHDRAWN

    # ── derived ──
    @property
    def open_status(self) -> str:
        """The token a freshly composed entry carries (``status[0]``)."""
        return self.status[0]

    @property
    def resolved_status(self) -> str:
        """The token ``apply_answer`` flips to (``status[1]``, else ``status[0]``).

        Elements beyond the second are recognised vocabulary only: declaring
        them stops a workspace having to rewrite 33 headings (Phase 0), but
        they are never *written* by this module.
        """
        return self.status[1] if len(self.status) > 1 else self.status[0]

    @property
    def withdrawn_status(self) -> str:
        """The token :meth:`QuestionsStore.withdraw` flips to."""
        return self.withdrawn

    @property
    def status_set(self) -> frozenset[str]:
        """Every recognised status word — the declared set plus the withdrawn
        word, so a withdrawn entry never reads as "no status"."""
        return frozenset(s.lower() for s in (*self.status, self.withdrawn))

    @property
    def level(self) -> int:
        """Heading level of an entry, taken from the ``heading`` template."""
        return _heading_level(self.heading)


@dataclass(frozen=True)
class QuestionsConfig:
    """A workspace's resolved ``[questions]`` section."""

    dir: str = DEFAULT_DIR
    anchor: str = DEFAULT_ANCHOR
    path: str = ""
    nudge: str = DEFAULT_NUDGE
    escalate_after: float | None = 24 * 3600.0
    queue: dict[str, str] = field(default_factory=dict)
    file: str = DEFAULT_FILE
    max_open: int = DEFAULT_MAX_OPEN
    min_interval_s: float = DEFAULT_MIN_INTERVAL_S
    #: ``off`` | ``commit`` | ``push`` — whether (and how far) ``questions_git``
    #: publishes what the tools write.  ``off`` starts no git process at all.
    sync: str = DEFAULT_SYNC
    #: The id ledger, a file name inside ``dir`` (epic 46 D11).
    claims: str = DEFAULT_CLAIMS
    git_remote: str = ""
    git_branch: str = ""
    git_retries: int = DEFAULT_GIT_RETRIES
    git_message: str = DEFAULT_GIT_MESSAGE
    #: Register a merge driver for the queue files in the repository's local
    #: git configuration, so the operator's own ``git pull`` merges them entry
    #: by entry (epic 46 D15).  Only ever acted on when ``sync`` is not off.
    git_merge_driver: bool = True
    fmt: QuestionsFormat = field(default_factory=QuestionsFormat)
    workspace_id: str = ""
    default_role: str | None = None
    roles_path: Path | None = None
    errors: tuple[str, ...] = ()


def _parse_duration(value: object) -> float | None:
    """``roles_config.parse_duration`` plus a ``<n>d`` day suffix.

    The epic's own defaults are written in days (``escalate_after = "24h"`` but
    ladders like ``7d``), and ``roles_config.parse_duration`` — a shared module
    this task does not own — accepts only ``s``/``m``/``h``.  Days are handled
    here rather than by widening the shared parser.
    """
    if isinstance(value, str):
        s = value.strip().lower()
        if s.endswith("d") and len(s) > 1:
            try:
                days = float(s[:-1])
            except ValueError:
                raise ValueError(f"Invalid duration: {value!r}")
            return None if days == 0.0 else days * 86400.0
    return roles_config.parse_duration(value)


def _heading_level(template: str) -> int:
    """Number of leading ``#`` in a heading template (default 2)."""
    m = re.match(r"^(#{1,6})(?!#)", template)
    return len(m.group(1)) if m else 2


def load_questions_config(
    workspace_dir: str,
    *,
    roles_path: Path | None = None,
) -> QuestionsConfig | None:
    """Load ``[questions]`` from the workspace's ``.claude/roles.toml``.

    Returns ``None`` when the store must be **inert** (state.md invariant 9):
    no roles.toml, an unparseable one, or no ``[questions]`` section.  An inert
    workspace has no store, so every entry point is a clean no-op — nothing is
    read, nothing is created, nothing raises.

    Recoverable problems (an unknown ``anchor``, a bad duration, a malformed
    ``id`` template) are recorded in ``errors`` and the default is used; they
    never make the section inert.
    """
    path = roles_path if roles_path is not None else roles_config.find_roles_file(workspace_dir)
    if path is None:
        return None

    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except Exception:
        return None

    section = raw.get("questions")
    if not isinstance(section, dict):
        return None

    errors: list[str] = []

    def _str(key: str, default: str) -> str:
        value = section.get(key, default)
        if not isinstance(value, str):
            errors.append(f"[questions].{key}: expected a string, ignored")
            return default
        return value

    dir_value = _str("dir", DEFAULT_DIR)

    anchor = _str("anchor", DEFAULT_ANCHOR)
    if anchor not in ("repo", "worktree", "path"):
        errors.append(f"[questions].anchor: unknown value {anchor!r}, using {DEFAULT_ANCHOR!r}")
        anchor = DEFAULT_ANCHOR

    anchor_path = _str("path", "")
    if anchor == "path" and not anchor_path:
        errors.append('[questions].path is required when anchor = "path"; falling back to "repo"')
        anchor = DEFAULT_ANCHOR

    nudge = _str("nudge", DEFAULT_NUDGE)

    raw_escalate = section.get("escalate_after", DEFAULT_ESCALATE_AFTER)
    try:
        escalate_after = _parse_duration(raw_escalate)
    except ValueError:
        errors.append(f"[questions].escalate_after: invalid duration {raw_escalate!r}, using default")
        escalate_after = _parse_duration(DEFAULT_ESCALATE_AFTER)

    queue: dict[str, str] = {}
    raw_queue = section.get("queue", {})
    if isinstance(raw_queue, dict):
        for role_id, filename in raw_queue.items():
            if isinstance(filename, str) and filename:
                queue[role_id] = filename
            else:
                errors.append(f"[questions.queue].{role_id}: expected a filename, ignored")
    elif raw_queue:
        errors.append("[questions.queue]: expected a table, ignored")

    flat_file = _str("file", DEFAULT_FILE)

    def _number(key: str, default: float) -> float:
        value = section.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"[questions].{key}: expected a number, using {default}")
            return float(default)
        return float(value)

    max_open = int(_number("max_open", DEFAULT_MAX_OPEN))
    min_interval_s = _number("min_interval_s", DEFAULT_MIN_INTERVAL_S)

    sync = _str("sync", DEFAULT_SYNC).strip().lower()
    if sync not in SYNC_MODES:
        errors.append(
            f"[questions].sync: unknown value {sync!r} (expected one of "
            f"{', '.join(SYNC_MODES)}), using {DEFAULT_SYNC!r}"
        )
        sync = DEFAULT_SYNC

    claims = _str("claims", DEFAULT_CLAIMS).strip()
    if not claims or "/" in claims or "\\" in claims or claims.startswith("."):
        errors.append(
            f"[questions].claims: expected a plain file name inside dir, using {DEFAULT_CLAIMS!r}"
        )
        claims = DEFAULT_CLAIMS

    git_remote, git_branch = "", ""
    git_retries, git_message = DEFAULT_GIT_RETRIES, DEFAULT_GIT_MESSAGE
    git_merge_driver = True
    raw_git = section.get("git", {})
    if isinstance(raw_git, dict):
        raw_driver = raw_git.get("merge_driver", True)
        if isinstance(raw_driver, bool):
            git_merge_driver = raw_driver
        else:
            errors.append("[questions.git].merge_driver: expected true or false, using true")
        for key in ("remote", "branch"):
            value = raw_git.get(key, "")
            if not isinstance(value, str):
                errors.append(f"[questions.git].{key}: expected a string, ignored")
                value = ""
            if key == "remote":
                git_remote = value.strip()
            else:
                git_branch = value.strip()
        raw_retries = raw_git.get("retries", DEFAULT_GIT_RETRIES)
        if isinstance(raw_retries, bool) or not isinstance(raw_retries, int):
            errors.append(f"[questions.git].retries: expected an integer, using {DEFAULT_GIT_RETRIES}")
        else:
            git_retries = max(0, min(10, raw_retries))
        raw_message = raw_git.get("message", DEFAULT_GIT_MESSAGE)
        if not isinstance(raw_message, str) or "{summary}" not in raw_message:
            errors.append("[questions.git].message: must be a string containing {summary}, using the default")
        else:
            git_message = raw_message
    elif raw_git:
        errors.append("[questions.git]: expected a table, ignored")

    fmt = _load_format(section.get("format"), errors)

    # workspace_id: the role catalog owns it when there is one (it survives a
    # rename, architecture §3.1).  A greenfield workspace has no roles at all —
    # ``load_catalog`` returns None for a roles.toml with no ``default`` — so
    # fall back to the raw key, then to the workspace directory name.
    catalog = roles_config.load_catalog(workspace_dir, path=path)
    if catalog is not None:
        workspace_id = catalog.workspace_id
        default_role: str | None = catalog.default_role
    else:
        raw_ws = raw.get("workspace_id")
        workspace_id = raw_ws if isinstance(raw_ws, str) and raw_ws else path.parent.parent.name
        default_role = None

    return QuestionsConfig(
        dir=dir_value,
        anchor=anchor,
        path=anchor_path,
        nudge=nudge,
        escalate_after=escalate_after,
        queue=queue,
        file=flat_file,
        max_open=max_open,
        min_interval_s=min_interval_s,
        sync=sync,
        claims=claims,
        git_remote=git_remote,
        git_branch=git_branch,
        git_retries=git_retries,
        git_message=git_message,
        git_merge_driver=git_merge_driver,
        fmt=fmt,
        workspace_id=workspace_id,
        default_role=default_role,
        roles_path=path,
        errors=tuple(errors),
    )


def _load_format(raw: object, errors: list[str]) -> QuestionsFormat:
    """Build a :class:`QuestionsFormat` from ``[questions.format]``."""
    if raw is None:
        return QuestionsFormat()
    if not isinstance(raw, dict):
        errors.append("[questions.format]: expected a table, ignored")
        return QuestionsFormat()

    id_template = raw.get("id", DEFAULT_ID)
    if not isinstance(id_template, str) or _parse_id_template(id_template) is None:
        errors.append(f"[questions.format].id: invalid template {id_template!r}, using {DEFAULT_ID!r}")
        id_template = DEFAULT_ID

    raw_status = raw.get("status", list(DEFAULT_STATUS))
    if isinstance(raw_status, list):
        status = tuple(s for s in raw_status if isinstance(s, str) and s.strip())
    else:
        status = ()
    if not status:
        errors.append("[questions.format].status: expected a non-empty list of tokens, using the default")
        status = DEFAULT_STATUS

    heading = raw.get("heading", DEFAULT_HEADING)
    if not isinstance(heading, str) or not re.match(r"^#{1,6}(?!#)\s", heading):
        errors.append(f"[questions.format].heading: invalid template {heading!r}, using the default")
        heading = DEFAULT_HEADING

    if "{status}" in heading and "[{status}]" not in heading:
        errors.append(
            "[questions.format].heading: the status placeholder must be bracketed "
            "([{status}]) — contract rule 3 only parses a bracketed token, so an "
            "entry written with this heading will never have its status flipped"
        )

    answer_template = raw.get("answer_template", DEFAULT_ANSWER_TEMPLATE)
    if not isinstance(answer_template, str) or "{answer}" not in answer_template:
        errors.append(
            "[questions.format].answer_template: must be a string containing {answer}, using the default"
        )
        answer_template = DEFAULT_ANSWER_TEMPLATE

    glob = raw.get("glob", DEFAULT_GLOB)
    if not isinstance(glob, str) or not glob:
        errors.append(f"[questions.format].glob: invalid pattern {glob!r}, using {DEFAULT_GLOB!r}")
        glob = DEFAULT_GLOB

    withdrawn = raw.get("withdrawn", DEFAULT_WITHDRAWN)
    if (
        not isinstance(withdrawn, str)
        or not re.fullmatch(r"[A-Za-z0-9_]+", withdrawn)
        or withdrawn.lower() == status[0].lower()
    ):
        errors.append(
            f"[questions.format].withdrawn: expected one status word other than "
            f"the open word {status[0]!r}, using {DEFAULT_WITHDRAWN!r}"
        )
        withdrawn = DEFAULT_WITHDRAWN

    return QuestionsFormat(
        id=id_template,
        status=status,
        heading=heading,
        answer_template=answer_template,
        glob=glob,
        withdrawn=withdrawn,
    )


# ── Id tokens (contract rule 2) ───────────────────────────────────────────────


class _IdTemplate(NamedTuple):
    prefix: str
    suffix: str
    width: int


#: ``Q-{n}`` / ``Q-{n:03d}`` / ``{n}-question`` …
_ID_TEMPLATE_RE = re.compile(r"^(?P<prefix>[^{}]*)\{n(?::0(?P<width>\d+)d?)?\}(?P<suffix>[^{}]*)$")

#: The optional short alpha suffix of rule 2 (``Q-200-ds``).  Deliberately
#: short: a long alpha run after the number is prose, not an id variant, and a
#: heading it appears on is simply not an entry (rule 6).
_ID_VARIANT = r"(?:-(?P<var>[A-Za-z]{1,4}))?"

#: Nothing word-ish may follow an id token, else it is not a well-formed id.
_ID_TAIL = r"(?![A-Za-z0-9_-])"


def _parse_id_template(template: str) -> _IdTemplate | None:
    m = _ID_TEMPLATE_RE.match(template)
    if m is None:
        return None
    width = int(m.group("width")) if m.group("width") else 0
    return _IdTemplate(prefix=m.group("prefix"), suffix=m.group("suffix"), width=width)


def _id_body(spec: _IdTemplate) -> str:
    return re.escape(spec.prefix) + r"(?P<num>\d+)" + re.escape(spec.suffix) + _ID_VARIANT


def _id_start_re(fmt: QuestionsFormat) -> re.Pattern[str]:
    """Matches a well-formed id **at the start** of a string (rule 1)."""
    spec = _parse_id_template(fmt.id) or _parse_id_template(DEFAULT_ID)
    assert spec is not None
    return re.compile("^" + _id_body(spec) + _ID_TAIL)


def _id_scan_re(fmt: QuestionsFormat) -> re.Pattern[str]:
    """Matches a well-formed id **anywhere**, used only for id allocation."""
    spec = _parse_id_template(fmt.id) or _parse_id_template(DEFAULT_ID)
    assert spec is not None
    return re.compile(r"(?<![A-Za-z0-9_])" + _id_body(spec) + _ID_TAIL)


def format_id(fmt: QuestionsFormat, number: int, variant: str = "") -> str:
    """Render *number* as an id token in this workspace's shape."""
    spec = _parse_id_template(fmt.id) or _parse_id_template(DEFAULT_ID)
    assert spec is not None
    digits = str(int(number)).rjust(spec.width, "0") if spec.width else str(int(number))
    token = f"{spec.prefix}{digits}{spec.suffix}"
    return f"{token}-{variant}" if variant else token


def parse_id(fmt: QuestionsFormat, token: str) -> tuple[int, str] | None:
    """Parse an id token into ``(number, variant)``; ``None`` if malformed.

    The identity of an id is ``(number, variant)`` and not its spelling, so
    ``Q-42`` and ``Q-042`` are the same entry — which is what keeps
    ``max + 1`` allocation and a caller-supplied qid in agreement.
    """
    m = _id_start_re(fmt).match(token.strip())
    if m is None or m.end() != len(token.strip()):
        return None
    return int(m.group("num")), (m.group("var") or "").lower()


# ── Entry parsing (contract rules 1, 3, 4, 6) ─────────────────────────────────


@dataclass(frozen=True)
class StatusToken:
    """A parsed status bracket: the word plus its span on the heading line."""

    word: str          # as written, e.g. "SUPERSEDED"
    start: int         # index of the word on the heading line
    end: int           # exclusive


@dataclass(frozen=True)
class Entry:
    """One parsed queue entry."""

    qid: str                     # the id token exactly as written on the heading
    number: int
    variant: str                 # "" or e.g. "ds"
    status: str | None           # lowercased status word, None when absent
    status_token: StatusToken | None
    heading: str                 # the heading line, verbatim
    start: int                   # line index of the heading
    end: int                     # exclusive line index of the boundary (rule 4)
    path: Path | None = None

    @property
    def key(self) -> tuple[int, str]:
        return (self.number, self.variant)


def _boundary_re(level: int) -> re.Pattern[str]:
    """Any heading of the same-or-higher level — the rule-4 boundary."""
    return re.compile(rf"^ {{0,3}}#{{1,{level}}}(?!#)(?:\s|$)")


def _entry_heading_re(level: int) -> re.Pattern[str]:
    """A heading at exactly the configured level."""
    return re.compile(rf"^ {{0,3}}#{{{level}}}(?!#)[ \t]+")


def parse_status(line: str, fmt: QuestionsFormat) -> StatusToken | None:
    """Find the status bracket on a heading line (contract rule 3).

    The status is *not* necessarily the first bracket — the reference workspace
    has headings whose first bracket is ``[D1]`` or ``[role="tablist"]``.  The
    first bracket whose **first word** is in the configured set wins; matching
    is case-insensitive so ``[SUPERSEDED by Q-269]`` is a declared
    ``superseded``, and everything after that first word is free text that is
    preserved verbatim on rewrite.
    """
    status_set = fmt.status_set
    for m in re.finditer(r"\[([^\]\n]*)\]", line):
        inner = m.group(1)
        wm = re.match(r"\s*([A-Za-z0-9_]+)", inner)
        if wm is None:
            continue
        if wm.group(1).lower() in status_set:
            base = m.start(1)
            return StatusToken(word=wm.group(1), start=base + wm.start(1), end=base + wm.end(1))
    return None


def parse_entries(
    lines: Sequence[str],
    fmt: QuestionsFormat,
    path: Path | None = None,
) -> list[Entry]:
    """Parse every entry in *lines* (a file split on ``\\n``).

    Rule 1: only a heading at the configured level whose text *begins* with a
    well-formed id is an entry.  Rule 6: everything else — a ``## Q-NNN``
    schema example, a ``## ✅ ANSWER …`` summary, a ``### Q-450 item 4``
    sub-heading — is not an entry and is never touched.
    """
    level = fmt.level
    heading_re = _entry_heading_re(level)
    boundary_re = _boundary_re(level)
    id_re = _id_start_re(fmt)

    starts: list[tuple[int, re.Match[str], re.Match[str]]] = []
    for index, line in enumerate(lines):
        hm = heading_re.match(line)
        if hm is None:
            continue
        im = id_re.match(line[hm.end():])
        if im is None:
            continue  # rule 6: not an entry, left exactly as found
        starts.append((index, hm, im))

    entries: list[Entry] = []
    for index, hm, im in starts:
        end = len(lines)
        for j in range(index + 1, len(lines)):
            if boundary_re.match(lines[j]):
                end = j
                break
        status_token = parse_status(lines[index], fmt)
        entries.append(
            Entry(
                qid=im.group(0),
                number=int(im.group("num")),
                variant=(im.group("var") or "").lower(),
                status=status_token.word.lower() if status_token else None,
                status_token=status_token,
                heading=lines[index],
                start=index,
                end=end,
                path=path,
            )
        )
    return entries


# ── Answer escaping (state.md invariant 11) ───────────────────────────────────

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: Line-leading shapes that could alter a later parse if a reader ever stripped
#: the indentation this module adds.  Guarding them is the "per-line guard" of
#: architecture §3.4; the 4-space indent is the "indented block".
_GUARD_PREFIXES = ("#", "<!--", "**", "```", "~~~")

_GUARD_RULE_RE = re.compile(r"^(?:-{3,}|={3,}|_{3,})\s*$")

#: Matches a bracketed status token at the very start of a (stripped) line, e.g.
#: ``[open]``, ``[resolved 2026-08-13]``, ``[OPEN]``.  Rule 3 only reads *bracketed*
#: tokens, so only the bracketed shape can ever be misread by the parser; an
#: unbracketed bare word (``Open the file…``, ``Resolved: proceed``) is structurally
#: inert on an indented answer line and must not receive a spurious backslash.
_STATUS_BRACKET_RE = re.compile(r"^\[([A-Za-z0-9_]+)")

ANSWER_MARKER_RE = re.compile(r"^ {0,3}<!--\s*answer:(\d+)\s*-->\s*$")

#: The withdrawal marker.  Like the answer marker it is only ever recognised
#: anchored at line start, and :func:`escape_answer_text` guards any line that
#: begins with ``<!--`` — so neither an answer nor a withdrawal reason can
#: forge it (epic 46 architecture §3.2).
WITHDRAWN_MARKER = "<!-- withdrawn -->"
WITHDRAWN_MARKER_RE = re.compile(r"^ {0,3}<!--\s*withdrawn\s*-->\s*$")

#: The line :meth:`QuestionsStore.mark_dispatched` writes; ``--reindex`` and
#: ``withdraw`` both read the relay message id back out of it.
DISPATCHED_RE = re.compile(r"^\s*\*\*Dispatched:\*\*\s+(\S+)\s+·\s+relay #(\d+)")


def _answer_marker(message_id: int | str) -> str:
    return f"<!-- answer:{int(message_id)} -->"


def _needs_guard(content: str, status_set: frozenset[str]) -> bool:
    if any(content.startswith(prefix) for prefix in _GUARD_PREFIXES):
        return True
    if _GUARD_RULE_RE.match(content):
        return True
    m = _STATUS_BRACKET_RE.match(content)
    if m is not None and m.group(1).lower() in status_set:
        return True
    return False


def _sanitise_inline(value: str) -> str:
    """Collapse a caller-supplied field to a single control-character-free line."""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", " ")
    text = _CONTROL_RE.sub("", text)
    return text.strip()


def _sanitise_heading_field(value: str) -> str:
    """Inline-sanitise *and* neutralise brackets.

    Brackets are frame syntax on a heading line (the status token lives in
    one), so a title or tag carrying ``[`` / ``]`` could change which bracket a
    later parse reads as the status.  The frame is this module's to own
    (brd D3), so it renders them as parentheses.
    """
    return _sanitise_inline(value).replace("[", "(").replace("]", ")")


_OPTIONS_HEADER = "**Options:**"
_OPTION_ITEM_RE = re.compile(r"^(\d+)\. (.*)$")


def _resolve_button_answer(
    lines: Sequence[str], entry: "Entry", answer_text: str, option_idx: int | None
) -> str:
    """The text to record for a button answer: the full option, when provably it.

    The relay reports the button label, ``"<n>. " + option[:64]`` (Telegram's
    cap), so a long option arrives truncated.  The entry's rendered
    ``**Options:**`` list still holds it whole.  It is used only when item
    ``option_idx + 1`` exists **and** starts with the label's text (after the
    ``"<n>. "`` prefix is stripped and the label is inline-sanitised the way
    the option was when rendered): the list holds only non-empty sanitised
    options, so an index can shift, and a mismatch must record what the human
    saw, never a different option.  Every other case returns *answer_text*
    unchanged.  The result goes through the same answer-block escaping as any
    answer (invariant 11).
    """
    if isinstance(option_idx, bool) or not isinstance(option_idx, int) or option_idx < 0:
        return answer_text
    wanted = option_idx + 1
    prefix = _OPTION_ITEM_RE.match(answer_text)
    if prefix is None or int(prefix.group(1)) != wanted:
        return answer_text
    label = _sanitise_inline(prefix.group(2))
    if not label:
        return answer_text

    body = [line.rstrip("\r") for line in lines[entry.start:entry.end]]
    headers = [i for i, line in enumerate(body) if line.rstrip() == _OPTIONS_HEADER]
    if not headers:
        return answer_text
    # The list is rendered after the body, so the last header is the real one.
    for line in body[headers[-1] + 1:]:
        item = _OPTION_ITEM_RE.match(line)
        if item is None:
            break
        if int(item.group(1)) == wanted:
            option = item.group(2).strip()
            if option.startswith(label):
                return f"{wanted}. {option}"
            return answer_text
    return answer_text


def escape_answer_text(text: str, fmt: QuestionsFormat | None = None) -> list[str]:
    """Render human answer text as lines that cannot forge structure.

    Three layers, all required (architecture §3.4):

    1. **Indent** — every content line is indented four spaces, so no produced
       line begins with ``#``, with a status bracket, or with an
       ``**Answered by:**``-shaped field, even after a leading-whitespace strip
       of up to the three spaces markdown allows before a heading.
    2. **Guard** — a line whose content would still start with a structural
       token is backslash-escaped, so a reader that fully ``lstrip``s each line
       still cannot see a heading, a fence, a comment marker or a status word.
    3. **Fence** — the block is wrapped in a backtick fence one longer than the
       longest backtick run in the text, so the answer can neither close the
       fence nor open a new one.

    Returns the block as a list of lines (no trailing newline).
    """
    fmt = fmt or QuestionsFormat()
    status_set = fmt.status_set

    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    normalised = normalised.replace("\t", "    ")
    normalised = _CONTROL_RE.sub("", normalised)

    longest_run = 0
    for run in re.findall(r"`+", normalised):
        longest_run = max(longest_run, len(run))
    fence = "`" * max(3, longest_run + 1)

    body: list[str] = []
    for raw_line in normalised.split("\n"):
        stripped = raw_line.lstrip()
        if not stripped:
            body.append("")
            continue
        indent = raw_line[: len(raw_line) - len(stripped)]
        if _needs_guard(stripped, status_set):
            stripped = "\\" + stripped
        body.append("    " + indent + stripped)

    # A trailing empty line inside the fence is noise, not information.
    while body and body[-1] == "":
        body.pop()

    return [f"{fence}text", *body, fence]


def render_answer_block(
    fmt: QuestionsFormat,
    *,
    qid: str,
    answer_text: str,
    answered_by: str,
    message_id: int,
    answered_at: str,
) -> list[str]:
    """Render the full answer block, marker line first.

    The ``<!-- answer:N -->`` marker is emitted by this module regardless of
    ``answer_template``, because idempotency (invariant 3) must not depend on a
    workspace's chosen wording.  Answer text can never forge it: the escaper
    guards a line starting with ``<!--`` and the marker is only ever recognised
    at line start.
    """
    answer_lines = escape_answer_text(answer_text, fmt)
    sentinel = "\x00ANSWER\x00"
    try:
        rendered = fmt.answer_template.format(
            answer=sentinel,
            answered_by=_sanitise_inline(answered_by),
            answered_at=_sanitise_inline(answered_at),
            message_id=int(message_id),
            qid=_sanitise_inline(qid),
        )
    except (KeyError, IndexError, ValueError) as exc:
        raise QuestionsStoreError(f"answer_template is not renderable: {exc}") from exc

    out: list[str] = [_answer_marker(message_id)]
    for line in rendered.split("\n"):
        if sentinel not in line:
            out.append(line)
            continue
        before, after = line.split(sentinel, 1)
        # The fence must start at column 0 whatever the template does with it.
        if before.strip():
            out.append(before.rstrip())
        out.extend(answer_lines)
        if after.strip():
            out.append(after.lstrip())
    return out


# ── Entry-level three-way merge (architecture §4.3) ───────────────────────────
#
# Written for ``questions_git`` (epic 46): the upstream's copy of a queue file
# against the local one.  Here since task 50, because the store's own write
# needs it too: an edit made without the lock while a write is in flight is
# merged in the same way (:meth:`QuestionsStore._put`).  Pure text; no git.


def _strip_blank_tail(lines: Sequence[str]) -> list[str]:
    out = list(lines)
    while out and out[-1].strip() == "":
        out.pop()
    return out


class _Split:
    """A queue file as a preamble plus one block per entry.

    A block runs from an entry's heading to the next *entry* heading, so
    anything between two entries travels with the first of them and the blocks
    partition the file exactly.
    """

    def __init__(self, text: str, fmt: QuestionsFormat) -> None:
        self.lines = text.split("\n")
        entries = parse_entries(self.lines, fmt)
        self.keys = [e.key for e in entries]
        self.entries = {e.key: e for e in entries}
        self.duplicate = len(self.keys) != len(set(self.keys))
        starts = [e.start for e in entries] + [len(self.lines)]
        self.preamble = self.lines[: starts[0]]
        self.spans = {e.key: (starts[i], starts[i + 1]) for i, e in enumerate(entries)}

    def block(self, key: tuple[int, str]) -> list[str] | None:
        span = self.spans.get(key)
        return None if span is None else self.lines[span[0]: span[1]]

    def body(self, key: tuple[int, str]) -> list[str] | None:
        """The block without its trailing blank lines — what is compared.

        The same entry has different trailing blank lines at the end of a file
        and in the middle of one; that is spacing, not content.
        """
        block = self.block(key)
        return None if block is None else _strip_blank_tail(block)


def _heading_without_status(entry: Entry) -> str:
    token = entry.status_token
    heading = entry.heading.rstrip("\r")
    if token is not None:
        heading = heading[: token.start] + heading[token.end:]
    return " ".join(heading.split())


def _is_subsequence(short: Sequence[str], long: Sequence[str]) -> bool:
    remaining = iter(long)
    return all(any(line == other for other in remaining) for line in short)


def _later_state(
    mine: list[str], mine_entry: Entry,
    other: list[str], other_entry: Entry,
    fmt: QuestionsFormat,
    base: list[str] | None = None,
) -> str | None:
    """Which of two versions of one entry is the other *plus what came after*.

    An entry only ever grows: asked → dispatched → answered, or → withdrawn
    (→ a late answer).  Each step keeps every line of the one before, flips
    the status word and adds lines.  So when two versions of the same question
    differ and one contains the other line for line, in order, the containing
    one is simply later, and taking it loses nothing.  That is the case a
    three-way base cannot settle when the base predates the entry — a twin
    carries another machine's question as it was when the twin was made, and
    the upstream has since recorded the answer.

    When the entry is in *base* too, the earlier version must itself contain
    every line of the base: otherwise it is not an earlier state at all but an
    edit — somebody deleted a line — and taking the "later" one would quietly
    put the line back (review round 5).

    ``"ours"`` | ``"theirs"`` | ``None`` (not one history: two different
    answers, two different questions under one id, a hand edit on each side).
    """
    if _heading_without_status(mine_entry) != _heading_without_status(other_entry):
        return None                           # two questions, one id
    mine_body = [line.rstrip("\r") for line in mine[1:]]
    other_body = [line.rstrip("\r") for line in other[1:]]
    in_other = _is_subsequence(mine_body, other_body)
    in_mine = _is_subsequence(other_body, mine_body)
    open_word = fmt.open_status.lower()
    mine_open, other_open = mine_entry.status == open_word, other_entry.status == open_word
    if not mine_open and not other_open and mine_entry.status != other_entry.status:
        return None                           # two different closures: a human decides
    if base is not None:
        base_body = [line.rstrip("\r") for line in base[1:]]
        earlier = mine_body if in_other else other_body
        if (in_other or in_mine) and not _is_subsequence(base_body, earlier):
            return None                       # the "earlier" one dropped a line: an edit
    if in_other and in_mine:                  # same body; only the status differs
        if mine_open != other_open:
            return "theirs" if mine_open else "ours"
        return None
    if in_other:
        # Theirs has everything of ours and more — unless it is the *open* one
        # and ours is not: then ours was closed while theirs was added to.
        return None if (other_open and not mine_open) else "theirs"
    if in_mine:
        return None if (mine_open and not other_open) else "ours"
    return None


def merge_queue_text(ours: str, base: str | None, theirs: str, fmt: QuestionsFormat) -> str | None:
    """Merge the upstream's copy of a queue file into the local one, by entry.

    The unit is the entry, never the line.  For each entry (and for the
    preamble): the two sides agree → take it; only one side changed it since
    *base* → take that side's; both changed it → take the one that is the
    other's later state (:func:`_later_state`), and if neither is,
    **refuse**.  New entries from the upstream are appended.  ``None`` means
    "cannot be merged automatically": the caller reports it and a human
    reconciles.

    This replaced ``git merge-file --union``, which kept both sides' lines of a
    conflicting hunk and merged their common tail — so two answers applied to
    one entry on two machines came out as one fence left open with the other's
    marker inside it, in a file that still parsed and so passed validation.
    A line merge cannot be trusted with a block-structured file.

    Whatever is taken from *ours* is kept byte for byte, spacing included.
    """
    o = _Split(ours, fmt)
    t = _Split(theirs, fmt)
    b = _Split(base if base is not None else "", fmt)
    if o.duplicate or t.duplicate:
        return None                           # an id already heads two entries

    def pick(mine: list[str] | None, base_: list[str] | None, other: list[str] | None) -> str:
        """``"ours"`` | ``"theirs"`` | ``"conflict"`` for one unit."""
        if mine == other:
            return "ours"
        if base is not None and mine == base_:
            return "theirs"
        if base is not None and other == base_:
            return "ours"
        return "conflict"

    # ── preamble ──
    verdict = pick(_strip_blank_tail(o.preamble), _strip_blank_tail(b.preamble),
                   _strip_blank_tail(t.preamble))
    if verdict == "conflict":
        return None
    if verdict == "theirs":
        tail = o.preamble[len(_strip_blank_tail(o.preamble)):]
        preamble = _strip_blank_tail(t.preamble) + (tail or ([""] if o.keys else []))
    else:
        preamble = list(o.preamble)

    # ── entries the local file has ──
    out: list[str] = preamble
    for key in o.keys:
        mine, other = o.body(key), t.body(key)
        block = o.block(key)
        assert mine is not None and block is not None
        if other is None:
            if b.body(key) is not None:
                return None                   # deleted upstream; not ours to decide
            out.extend(block)                 # new here, unknown upstream
            continue
        verdict = pick(mine, b.body(key), other)
        if verdict == "conflict":
            later = _later_state(mine, o.entries[key], other, t.entries[key], fmt, b.body(key))
            if later is None:
                return None
            verdict = later
        if verdict == "theirs":
            out.extend(other + block[len(mine):])     # their content, our spacing
        else:
            out.extend(block)

    # ── entries only the upstream has ──
    for key in t.keys:
        if key in o.spans:
            continue
        if b.body(key) is not None:
            return None                       # deleted here; refuse to resurrect or drop
        other = t.body(key)
        assert other is not None
        out = _strip_blank_tail(out)
        if out:
            # A blank line in the file's own line ending — and an ending for a
            # last line that had none (a file without a final newline).
            crlf = "\r\n" in ours
            if crlf and not out[-1].endswith("\r"):
                out[-1] += "\r"
            out.append("\r" if crlf else "")
        out.extend(other)
        out.append("")

    merged = "\n".join(out)
    check = _Split(merged, fmt)
    if check.duplicate or set(check.keys) != set(o.keys) | set(t.keys):
        return None
    return merged


def explain_merge_refusal(ours: str, base: str | None, theirs: str, fmt: QuestionsFormat) -> str:
    """Why :func:`merge_queue_text` refused, naming the entries — for a human."""

    def ids(text: str) -> dict[tuple[int, str], str]:
        return {e.key: e.qid for e in parse_entries(text.split("\n"), fmt)}

    o, t = _Split(ours, fmt), _Split(theirs, fmt)
    b = _Split(base if base is not None else "", fmt)
    names = {**ids(theirs), **ids(ours)}

    def listed(keys: list[tuple[int, str]]) -> str:
        return ", ".join(names.get(k, str(k[0])) for k in sorted(keys))

    reasons: list[str] = []
    if o.duplicate or t.duplicate:
        side = "the local file" if o.duplicate else "the upstream file"
        reasons.append(f"an id heads two entries in {side}")
    taken, edited = [], []
    for key in o.keys:
        mine, other = o.body(key), t.body(key)
        if other is None or mine == other:
            continue
        old = b.body(key)
        if _later_state(mine, o.entries[key], other, t.entries[key], fmt, old) is not None:
            continue                          # one is the other's later state: mergeable
        if base is None:
            edited.append(key)                # no common version to tell which
        elif old is None:
            taken.append(key)                 # two different questions, one id
        elif mine != old and other != old:
            edited.append(key)
    if taken:
        reasons.append(
            f"{listed(taken)} was given to two different questions (one here, one upstream)"
        )
    if edited:
        reasons.append(f"{listed(edited)} differs here and upstream and neither is the older version")
    gone_upstream = [k for k in o.keys if k not in t.spans and b.body(k) is not None]
    gone_here = [k for k in t.keys if k not in o.spans and b.body(k) is not None]
    if gone_upstream:
        reasons.append(f"{listed(gone_upstream)} was removed upstream")
    if gone_here:
        reasons.append(f"{listed(gone_here)} was removed here")
    if not reasons:
        reasons.append("the text before the first entry was changed on both sides")
    return "; ".join(reasons)


def merge_ledger_text(
    ours: str,
    base: str | None,
    theirs: str,
    claim_re: "re.Pattern[str]",
) -> str | None:
    """Merge two copies of the claims ledger: the union of their claim lines.

    A line both sides have is kept once.  **The same id claimed differently on
    the two sides is a collision** — exactly what a claim exists to prevent —
    and is refused.  A line one side pruned is dropped.
    """

    def key_of(line: str) -> tuple[int, str] | None:
        m = claim_re.match(line)
        if m is None:
            return None
        return int(m.group("num")), (m.group("var") or "").lower()

    def claims(text: str | None) -> dict[tuple[int, str], str]:
        found: dict[tuple[int, str], str] = {}
        for line in (text or "").split("\n"):
            key = key_of(line)
            if key is not None:
                found[key] = line.rstrip("\r")
        return found

    mine, other, old = claims(ours), claims(theirs), claims(base)
    drop: set[tuple[int, str]] = set()
    add: list[str] = []
    for key, line in other.items():
        if key not in mine:
            if key in old:
                continue                      # we pruned it; stay pruned
            add.append(line)
        elif mine[key] != line and key not in old:
            return None                       # one id, two different claims
    for key in mine:
        if key not in other and key in old:
            drop.add(key)                     # pruned upstream
    lines = [line for line in ours.split("\n") if key_of(line) not in drop]
    if add:
        lines = _strip_blank_tail(lines)
        suffix = "\r" if lines and lines[-1].endswith("\r") else ""
        lines.extend(line + suffix for line in add)
        lines.append("")
    return "\n".join(lines)


# ── Anchor resolution (architecture §3.1) ─────────────────────────────────────


class AnchorResolution(NamedTuple):
    """``(root, workspace_id)`` plus the mode that actually produced the root."""

    root: Path
    workspace_id: str
    mode: str


def _read_gitdir_file(path: Path) -> Path | None:
    """Parse a ``.git`` *file* (``gitdir: …``) into an absolute path."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("gitdir:"):
            target = line[len("gitdir:"):].strip()
            if not target:
                return None
            candidate = Path(target)
            if not candidate.is_absolute():
                candidate = (path.parent / candidate)
            return candidate
    return None


def _find_git(start: Path) -> tuple[Path, Path] | None:
    """Nearest ``(git_dir, worktree_root)`` at or above *start*, else None."""
    current = start
    while True:
        dot_git = current / ".git"
        if dot_git.is_dir():
            return dot_git, current
        if dot_git.is_file():
            git_dir = _read_gitdir_file(dot_git)
            if git_dir is not None:
                return git_dir, current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _git_common_dir(git_dir: Path) -> Path:
    """Resolve a worktree's git dir to the repository's common dir."""
    commondir = git_dir / "commondir"
    try:
        text = commondir.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return git_dir
    if not text:
        return git_dir
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = git_dir / candidate
    try:
        return candidate.resolve()
    except OSError:
        return candidate


_GIT_SECTION_RE = re.compile(r'^\[([A-Za-z0-9_-]+)(?:\s+"[^"]*")?\]')


def _is_bare(common_dir: Path) -> bool:
    """True when *common_dir* belongs to a repository with no working tree.

    Only ``bare`` entries inside the ``[core]`` section (including
    ``[core "sub"]`` subsections) are considered.  A ``bare = true`` key
    under any other section (e.g. ``[branch "main"]``) is ignored.  When
    multiple ``bare`` lines appear inside ``[core]``, the *last* one wins,
    matching git's own last-value-wins behaviour within a section.
    """
    if common_dir.name != ".git":
        return True
    config = common_dir / "config"
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    in_core = False
    result = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith(";"):
            continue
        if stripped.startswith("["):
            sm = _GIT_SECTION_RE.match(stripped)
            in_core = bool(sm and sm.group(1).lower() == "core")
            continue
        if not in_core:
            continue
        m = re.match(r"^bare\s*=\s*(\S+)", stripped)
        if m is not None:
            result = m.group(1).lower() in ("true", "yes", "1", "on")
    return result


def git_common_dir_for(start: Path) -> Path | None:
    """The common git dir of the repository containing *start*, or ``None``.

    Filesystem only (no ``git`` binary) — the same reading of ``.git`` that
    anchor resolution uses.  Where the store keeps its lock, and where
    ``questions_git`` keeps its sync state.
    """
    found = _find_git(Path(start))
    if found is None:
        return None
    common = _git_common_dir(found[0])
    return common if common.is_dir() else None


def _nearest_marker_root(start: Path) -> Path:
    """Nearest ancestor carrying ``.claude`` (the non-git fall-back), else cwd."""
    current = start
    while True:
        if (current / ".claude").exists():
            return current
        parent = current.parent
        if parent == current:
            return start
        current = parent


def resolve_anchor(start_dir: str | os.PathLike[str], config: QuestionsConfig) -> AnchorResolution:
    """Resolve the queue's root directory (architecture §3.1).

    The ladder::

        anchor = "repo"      → the repository's common git dir → its parent,
                               i.e. the primary worktree root; if that root has
                               no working tree (bare), fall through to the
                               cwd's own worktree root
        anchor = "worktree"  → the cwd's worktree root
        anchor = "path"      → the configured absolute path (``~`` expanded)
        not a git repo       → nearest ancestor holding ``.claude``, else cwd

    **Pure and side-effect free.**  It creates no directory, runs no
    subprocess and touches no git state — the ``.git`` metadata it needs
    (``gitdir:`` pointer, ``commondir``, ``core.bare``) is read directly.
    """
    start = Path(start_dir).expanduser()
    try:
        start = start.resolve()
    except OSError:
        start = Path(os.path.abspath(str(start)))

    workspace_id = config.workspace_id or start.name

    if config.anchor == "path":
        target = Path(config.path).expanduser()
        if target.is_absolute():
            return AnchorResolution(target, workspace_id, "path")
        # A relative ``path`` is a config error; load_questions_config already
        # recorded it. Degrade to the repo ladder rather than writing somewhere
        # surprising relative to the process cwd.

    found = _find_git(start)
    if found is None:
        return AnchorResolution(_nearest_marker_root(start), workspace_id, "non-git")

    git_dir, worktree_root = found

    if config.anchor == "worktree":
        return AnchorResolution(worktree_root, workspace_id, "worktree")

    common = _git_common_dir(git_dir)
    if _is_bare(common):
        # A bare repository has no primary worktree to anchor to.
        return AnchorResolution(worktree_root, workspace_id, "repo→worktree")

    primary = common.parent
    if not primary.is_dir():
        return AnchorResolution(worktree_root, workspace_id, "repo→worktree")
    return AnchorResolution(primary, workspace_id, "repo")


# ── The store ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NewEntry:
    """What ``create_entry`` allocated and wrote."""

    qid: str
    path: Path
    rel_path: str
    workspace_id: str


@dataclass(frozen=True)
class WithdrawResult:
    """What :meth:`QuestionsStore.withdraw` found and did.

    Carries everything the caller needs to finish the withdrawal on the relay —
    the title for the Telegram text and the relay message id from the entry's
    ``**Dispatched:**`` line — read under the same lock as the write.
    """

    outcome: WithdrawOutcome
    qid: str = ""
    status: str | None = None      # the status word now on the heading (lowercased)
    title: str = ""
    rel_path: str = ""
    message_id: int | None = None

    @property
    def ok(self) -> bool:
        """True when the entry is withdrawn after the call, by it or before it."""
        return self.outcome in (
            WithdrawOutcome.WITHDRAWN,
            WithdrawOutcome.ALREADY_WITHDRAWN,
        )


class Capture:
    """The overlay behind :meth:`QuestionsStore.capture`.

    ``writes`` maps a file to the text it *would* hold.  Reads made by the
    store while the capture is active see these texts instead of the disk.
    """

    def __init__(self) -> None:
        self.writes: dict[Path, str] = {}
        #: Paths the mutation itself wrote, as opposed to ones only seeded.
        self.touched: set[Path] = set()
        #: What each file held on disk when the store last read it inside this
        #: capture (``None``: it did not exist) — the text its overlay entry was
        #: computed from.  :meth:`QuestionsStore.materialize` compares the disk
        #: with it before writing (task 50).
        self.bases: dict[Path, str | None] = {}
        #: Files :meth:`QuestionsStore.materialize` found changed by another
        #: writer since that read, and merged rather than overwrote.
        self.merged: list[Path] = []

    def seed(self, path: Path, text: str) -> None:
        """Pretend *path* holds *text* (e.g. the upstream's copy of the file)."""
        self.writes[Path(path)] = text


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ── The one disk write (architecture §3.3; task 50) ───────────────────────────
#
# The store lock orders the tools' writes.  It does not order a session's
# editor or a human, who take no lock: such an edit can land between the
# moment a write reads a file and the moment it puts the new text in place —
# for ``questions_git`` that is the whole of a push, seconds.  Replacing the
# file then silently discards the edit (hyppie-flow Q-626).  So every write
# here (1) compares the disk with the text it read, merging in whatever
# changed since, and (2) installs the result only if the file still holds what
# it looked at — a compare-and-swap built on an atomic *exchange*.  When the
# swap finds another writer's file, it trades back: that very file, not a
# copy, is what stays in place, so an editor still writing into it writes into
# the queue file.  Then the write looks again.


#: A write whose text was not computed from a read of the file under the lock:
#: there is nothing to compare the disk with, so nothing is merged before the
#: first look (the swap still never replaces anything but what that look saw).
_UNREAD: object = object()

#: Looks a write takes — "read, merge, swap; the file changed in between, so
#: look again" — before it gives up and leaves the file to the other writer.
#: One is the normal case; a second needs an edit to land in the microseconds
#: between a look and its swap.
_PUT_ROUNDS = 8

_AT_FDCWD = -100
_RENAME_EXCHANGE = 2
_renameat2_fn: list[object] = []


def _renameat2() -> object | None:
    """libc's ``renameat2``, or ``None`` where there is none (not Linux)."""
    if not _renameat2_fn:
        fn: object | None = None
        if sys.platform.startswith("linux"):
            try:
                import ctypes

                libc = ctypes.CDLL(None, use_errno=True)
                fn = libc.renameat2
                fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
                fn.restype = ctypes.c_int
            except (OSError, AttributeError):
                fn = None
        _renameat2_fn.append(fn)
    return _renameat2_fn[0]


def _exchange(a: str, b: Path) -> bool:
    """Swap the files named *a* and *b* in one atomic step.

    False when this kernel or filesystem cannot; ``FileNotFoundError`` when
    *b* does not exist.
    """
    fn = _renameat2()
    if fn is None:
        return False
    import ctypes

    rc = fn(_AT_FDCWD, os.fsencode(a), _AT_FDCWD, os.fsencode(str(b)), _RENAME_EXCHANGE)  # type: ignore[operator]
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM):
        return False
    raise OSError(err, os.strerror(err), str(b))


def _fsync_dir(directory: Path) -> None:
    """Durability of a rename or link in *directory*.  Best-effort."""
    try:
        dir_fd = os.open(str(directory), os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _read_bytes(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _decode(data: bytes | None) -> str | None:
    return None if data is None else data.decode("utf-8")


def _install(path: Path, data: bytes, expected: bytes | None) -> bool:
    """Put *data* at *path* if, and only if, *path* holds *expected*.

    *expected* ``None`` means "no file".  ``True``: done.  ``False``: *path*
    held something else — another writer's file — and is left exactly as that
    writer left it: the same file, not a copy, so an editor still writing into
    it is writing into the queue file.  A reader sees either the old file or
    the new one, never a partial one, and a writer that dies before the swap
    leaves the original untouched (architecture §3.3, unchanged).

    Where the kernel can exchange two names (Linux ``renameat2``), this is
    exact: the new file and the old one trade places, the old one is read back
    *after* the swap, and if it is not *expected* they trade back.  A missing
    file is created with a hard link, which never replaces one that appears
    meanwhile; a file that disappears is not put back.  Elsewhere the file is
    compared just before an ``os.replace``, and a write in the microseconds
    between the two is not seen.

    Raises :class:`ConcurrentEditError` only when, during the trade back, a
    third writer had replaced this write's file: that writer's file is kept
    beside the queue (:func:`_rescue`), the second's is in place.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    #: True while *tmp* names somebody else's file, which must not be deleted.
    theirs_at_tmp = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for _ in range(4):
            if expected is None:
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    return False              # somebody created it meanwhile
                except OSError:
                    break                     # no hard links here
                _fsync_dir(path.parent)
                return True
            try:
                if not _exchange(tmp, path):
                    break
            except FileNotFoundError:
                return False                  # removed meanwhile: not ours to recreate
            theirs_at_tmp = True
            with open(tmp, "rb") as fh:
                old = fh.read()
            if old == expected:
                theirs_at_tmp = False         # what we looked at: ours to drop
                _fsync_dir(path.parent)
                return True
            # Another writer's file.  Trade back, so it is the file again.
            if not _exchange(tmp, path):
                raise OSError(errno.EIO, "the exchange back failed; the other writer's file is " + tmp)
            with open(tmp, "rb") as fh:
                back = fh.read()
            if back == data:
                theirs_at_tmp = False         # our own file came back: drop it
                return False
            rescued = _rescue(tmp, path)
            theirs_at_tmp = False
            raise ConcurrentEditError(
                path,
                f"{path.name} was replaced twice within an instant while this write "
                f"was installing it; the file holds the first replacement, the "
                f"second is saved as {rescued.name}; nothing of this write was written",
                rescued,
            )
        if _read_bytes(path) != expected:
            return False
        os.replace(tmp, path)
    finally:
        if not theirs_at_tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    _fsync_dir(path.parent)
    return True


def _rescue(name: str | Path, path: Path) -> Path:
    """Keep the file at *name* (somebody's, displaced) beside *path*, by rename.

    A rename keeps the very file, so a writer still writing into it writes
    into the kept copy.  The name is a dotfile — never taken for a queue file
    or published — and unique, however many rescues land in one second.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1, 1000):
        target = path.with_name(f".{path.name}.unmerged-{stamp}-{os.getpid()}-{n}")
        try:
            os.link(str(name), str(target))
        except FileExistsError:
            continue
        except OSError:
            if target.exists():
                continue
            os.rename(str(name), str(target))
            return target
        os.unlink(str(name))
        return target
    raise QuestionsStoreError(f"no free name beside {path} to keep a displaced file in")


class _PutResult(NamedTuple):
    written: bool          # the file's content changed
    merged: bool           # another writer's change was merged in
    text: str              # what the file holds now, as far as this write knows


def _describe_overlap(edited: str, base: str | None, ours: str, fmt: QuestionsFormat) -> str:
    """Which entries make two changes to one file unmergeable — for a human."""
    e, b, o = _Split(edited, fmt), _Split(base or "", fmt), _Split(ours, fmt)
    names: dict[tuple[int, str], str] = {}
    for split in (b, o, e):
        names.update({key: entry.qid for key, entry in split.entries.items()})
    both: list[tuple[int, str]] = []
    removed: list[tuple[int, str]] = []
    for key in sorted(set(e.keys) | set(o.keys)):
        mine, old, other = e.body(key), b.body(key), o.body(key)
        if mine is None or other is None:
            if old is not None:
                removed.append(key)
            continue
        if mine != old and other != old and mine != other:
            both.append(key)
    parts: list[str] = []
    if both:
        parts.append("both change " + ", ".join(names[k] for k in both))
    if removed:
        parts.append("one of them removes " + ", ".join(names[k] for k in removed))
    if e.duplicate:
        parts.append("an id heads two entries in the other writer's text")
    return "; ".join(parts) or "both change the text before the first entry"


class QuestionsStore:
    """Read/write access to one workspace's question queue.

    Constructed against an already-resolved *root* so the listener can
    re-resolve the anchor at apply time (invariant 7) and hand the result in.
    """

    def __init__(self, config: QuestionsConfig, root: Path) -> None:
        self.config = config
        self.root = Path(root)
        #: Lower bound on the id high-water mark.  ``questions_git`` sets it to
        #: the highest id the upstream branch contains, so an id is allocated
        #: above everything known anywhere, not just in this checkout.
        self.id_floor = 0
        self._local = threading.local()
        self._lock_path_cache: Path | None = None

    # ── layout ──

    @property
    def fmt(self) -> QuestionsFormat:
        return self.config.fmt

    @property
    def workspace_id(self) -> str:
        return self.config.workspace_id

    @property
    def queue_dir(self) -> Path:
        directory = Path(self.config.dir).expanduser()
        return directory if directory.is_absolute() else self.root / directory

    @property
    def answered_dir(self) -> Path:
        return self.queue_dir / ANSWERED_DIRNAME

    @property
    def claims_path(self) -> Path:
        """The id ledger (epic 46 D11)."""
        return self.queue_dir / self.config.claims

    def rel_path(self, path: Path) -> str:
        """The path of *path* relative to the anchor root (index-friendly)."""
        try:
            return str(Path(path).relative_to(self.root))
        except ValueError:
            return str(path)

    def queue_file_for_role(self, role: str | None) -> Path | None:
        """The queue file a role writes to, or ``None`` when it is chat-only.

        A role absent from ``[questions.queue]`` has no queue (brd §5).  A
        workspace that declares no queue map at all degenerates to a single
        flat file, which is the greenfield adoption test.
        """
        if not self.config.queue:
            return self.queue_dir / self.config.file
        if role is None:
            role = self.config.default_role
        if role is None or role not in self.config.queue:
            return None
        return self.queue_dir / self.config.queue[role]

    def queue_files(self) -> list[Path]:
        """Every file that is part of this workspace's queue set."""
        found: dict[Path, None] = {}
        if self.config.queue:
            for filename in self.config.queue.values():
                found[self.queue_dir / filename] = None
        else:
            found[self.queue_dir / self.config.file] = None
        try:
            for path in sorted(self.queue_dir.glob(self.fmt.glob)):
                if path.is_file():
                    found[path] = None
        except OSError:
            pass
        # A file that exists only in an active capture (seeded from the
        # upstream, not yet on disk) is part of the queue set too.
        capture = self._capture
        if capture is not None:
            for path in capture.writes:
                if path.parent == self.queue_dir and fnmatch.fnmatch(path.name, self.fmt.glob):
                    found[path] = None
        # The ledger is never a queue file, whatever the glob says.
        found.pop(self.claims_path, None)
        return list(found)

    def scan_files(self) -> list[Path]:
        """The queue set **plus** ``answered/`` — the id-allocation scope.

        Scanning ``answered/`` is what stops an archived entry's id being
        reissued (contract rule 2).
        """
        files = list(self.queue_files())
        try:
            for path in sorted(self.answered_dir.glob("*.md")):
                if path.is_file():
                    files.append(path)
        except OSError:
            pass
        return files

    # ── reading ──

    def _read_lines(self, path: Path) -> list[str] | None:
        """Read *path* split on ``\\n``; ``None`` when it does not exist.

        ``"\\n".join(read_lines(p)) == p.read_text()`` exactly, so a rewrite
        preserves every byte this module did not deliberately change.

        Inside a :meth:`capture`, a captured file is read from the overlay.

        A read from the disk under the lock is remembered as the text a later
        write of *path* is computed from (:meth:`_note_read`).
        """
        capture = self._capture
        if capture is not None and path in capture.writes:
            return capture.writes[path].split("\n")
        try:
            # newline="" disables universal-newline translation: a CRLF file must
            # round-trip byte-for-byte, not be silently rewritten to LF.
            with open(path, "r", encoding="utf-8", newline="") as fh:
                text = fh.read()
        except FileNotFoundError:
            self._note_read(path, None)
            return None
        except IsADirectoryError as exc:
            raise QuestionsStoreError(f"{path} is a directory, not a queue file") from exc
        except UnicodeDecodeError as exc:
            raise QuestionsStoreError(f"{path} is not valid UTF-8: {exc}") from exc
        except OSError as exc:
            raise QuestionsStoreError(f"{path} could not be read: {exc}") from exc
        self._note_read(path, text)
        return text.split("\n")

    def _note_read(self, path: Path, text: str | None) -> None:
        """Remember what *path* held when it was read (task 50).

        Inside a capture, in the capture (``Capture.bases``): its overlay is
        computed from this text.  Otherwise, while the lock is held, for the
        lock's scope: a mutator reads, then writes, under one lock.  The latest
        read wins — whatever a write puts in a file was computed from the last
        time the file was read from the disk.
        """
        capture = self._capture
        if capture is not None:
            capture.bases[Path(path)] = text
            return
        seen = getattr(self._local, "seen", None)
        if seen is not None:
            seen[Path(path)] = text

    def entries_in(self, path: Path) -> list[Entry]:
        """Every entry in *path* (empty when the file does not exist)."""
        lines = self._read_lines(path)
        if lines is None:
            return []
        return parse_entries(lines, self.fmt, path)

    def all_entries(self) -> list[Entry]:
        entries: list[Entry] = []
        for path in self.queue_files():
            entries.extend(self.entries_in(path))
        return entries

    def count_open(self, role: str | None = None) -> int:
        """Open entries — the durable counter behind ``max_open`` (brd D12)."""
        open_token = self.fmt.open_status.lower()
        if role is not None:
            target = self.queue_file_for_role(role)
            paths = [target] if target is not None else []
        else:
            paths = self.queue_files()
        return sum(
            1
            for path in paths
            for entry in self.entries_in(path)
            if entry.status == open_token
        )

    def next_id(self) -> str:
        """The id ``create_entry`` would allocate next (``max + 1``).

        Read without the lock — diagnostics only.  The allocation that matters
        happens inside :meth:`create_entry`'s critical section.
        """
        return format_id(self.fmt, self._max_number() + 1)

    def high_water_mark(self) -> int:
        """The highest id number in use or reserved (public face of the scan)."""
        return self._max_number()

    def read_text(self, path: Path) -> str | None:
        """The store's view of *path* — the capture overlay first, then the
        disk — or ``None`` when the file does not exist."""
        lines = self._read_lines(path)
        return None if lines is None else "\n".join(lines)

    def _max_number(self) -> int:
        """High-water mark across the queue set and ``answered/``.

        Ids are collected from **heading lines at any level**, plus the names
        of ``answered/`` sidecar files.  Two deliberate choices:

        * *any* level, and *anywhere* in the heading, so a ``### Q-450 item 4``
          sub-heading or a ``## Q-388 — …after Q-253`` cross-reference still
          raises the mark.  Allocating high is always safe; reissuing is not.
        * headings only, never body text — the escaper guarantees no answer
          text can produce a line starting with ``#``, so a hostile answer
          cannot inflate the counter.

        Epic 46 adds two more sources: every id in the claims ledger, and
        :attr:`id_floor`.
        """
        scan_re = _id_scan_re(self.fmt)
        any_heading_re = re.compile(r"^ {0,3}#{1,6}(?!#)(?:\s|$)")
        highest = 0
        for path in self.scan_files():
            lines = self._read_lines(path)
            if lines is None:
                continue
            for line in lines:
                if not any_heading_re.match(line):
                    continue
                for m in scan_re.finditer(line):
                    highest = max(highest, int(m.group("num")))
            m = scan_re.match(path.stem)
            if m is not None and m.end() == len(path.stem):
                highest = max(highest, int(m.group("num")))
        for number, _variant in self.claimed_ids():
            highest = max(highest, number)
        return max(highest, int(self.id_floor))

    # ── locking ──

    @property
    def lock_path(self) -> Path:
        """Where the store's ``flock`` file lives.

        In a git work tree: ``<common git dir>/claude-questions.lock`` — one
        lock per repository, shared by every worktree, and invisible to
        ``git status`` (``<dir>/.lock`` showed up as an untracked file in every
        adopting repository).  Anywhere else: ``<dir>/.lock``, as before.
        """
        if self._lock_path_cache is None:
            common = git_common_dir_for(self.queue_dir)
            self._lock_path_cache = (
                common / GIT_LOCK_FILENAME if common is not None
                else self.queue_dir / LOCK_FILENAME
            )
        return self._lock_path_cache

    @property
    def legacy_lock_path(self) -> Path:
        return self.queue_dir / LOCK_FILENAME

    @property
    def _capture(self) -> Capture | None:
        return getattr(self._local, "capture", None)

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Exclusive ``flock`` for the whole critical section.

        Every mutation — and the whole of [scan → allocate → compose → append →
        fsync] — happens inside this, which is what makes id allocation safe
        under parallelism (brd §2.7).

        **Re-entrant** per store instance and thread: ``questions_git`` holds
        it across a whole transaction (fetch, allocate, push, write) and the
        mutators it calls take it again.

        **Dual locking** (epic 46 D14): while a legacy ``<dir>/.lock`` exists,
        it is locked as well.  A ``questions`` MCP server started before the
        upgrade keeps running the old code, which knows only that file; taking
        both keeps the two generations mutually exclusive.  The legacy file is
        never *created* here, so deleting it ends the dual locking.
        """
        depth = getattr(self._local, "lock_depth", 0)
        if depth:
            self._local.lock_depth = depth + 1
            try:
                yield
            finally:
                self._local.lock_depth -= 1
            return

        primary = self.lock_path
        legacy = self.legacy_lock_path
        handles = []
        try:
            try:
                primary.parent.mkdir(parents=True, exist_ok=True)
                handle = open(primary, "a+")
            except OSError as exc:
                if primary == legacy:
                    raise QuestionsStoreError(f"{primary} could not be opened: {exc}") from exc
                # The git directory is not writable from here — a sandboxed
                # session, a linked worktree whose common dir is outside the
                # sandbox.  Fall back to the file beside the queue rather than
                # refuse to write at all: that is where the lock always was,
                # and a workspace that never asked for git sync must keep
                # working exactly as before (epic 46 D13).  The cost is that
                # this process and one that *can* reach the git directory no
                # longer exclude each other; the dual locking below closes
                # that gap from the other side as soon as this file exists.
                try:
                    legacy.parent.mkdir(parents=True, exist_ok=True)
                    handle = open(legacy, "a+")
                except OSError as exc2:
                    raise QuestionsStoreError(
                        f"neither {primary} ({exc}) nor {legacy} ({exc2}) could be opened"
                    ) from exc2
                primary = legacy
                self._lock_path_cache = legacy
            handles.append(handle)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

            if legacy != primary and legacy.is_file():
                try:
                    legacy_handle = open(legacy, "r+")
                except OSError:
                    legacy_handle = None     # removed between the check and the open
                if legacy_handle is not None:
                    handles.append(legacy_handle)
                    fcntl.flock(legacy_handle.fileno(), fcntl.LOCK_EX)

            self._local.lock_depth = 1
            # What this lock's scope has read from each file (_note_read): a
            # direct write compares the disk with it.  Never carried over to the
            # next scope — between two scopes anyone may edit the file.
            self._local.seen = {}
            try:
                yield
            finally:
                self._local.lock_depth = 0
                self._local.seen = None
        finally:
            for handle in reversed(handles):
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                handle.close()

    # ── capture (epic 46 architecture §3.6) ──

    @contextmanager
    def capture(self) -> Iterator[Capture]:
        """Run mutations against an overlay instead of the disk.

        Inside the block every write the store makes lands in
        ``Capture.writes`` and every read sees those texts first; nothing
        touches a file until :meth:`materialize`.  That lets a caller learn
        exactly what a mutation *would* write — and have another party accept
        it — before committing to it locally.

        Holds the store lock for the duration; not nestable.
        """
        if self._capture is not None:
            raise QuestionsStoreError("a capture is already active on this store")
        with self.lock():
            capture = Capture()
            self._local.capture = capture
            try:
                yield capture
            finally:
                self._local.capture = None

    def materialize(self, capture: Capture) -> list[Path]:
        """Write every captured file to disk, atomically, one by one.

        Returns the paths whose content actually changed.  Must not be called
        inside the capture it materializes.

        Each file goes through :meth:`_put` against ``capture.bases``: a file
        somebody edited since the capture read it gets that edit merged in
        (and is listed in ``capture.merged``), or — when the two cannot be
        merged — :class:`ConcurrentEditError` is raised and that file is left
        with the other writer's text.  Files before it are already written.
        """
        written: list[Path] = []
        with self.lock():
            for path, text in capture.writes.items():
                result = self._put(path, text, capture.bases.get(path, _UNREAD))
                if result.merged:
                    capture.merged.append(path)
                if result.written:
                    written.append(path)
        return written

    def _write(self, path: Path, text: str) -> None:
        """The single write path: the overlay when capturing, else the disk."""
        capture = self._capture
        if capture is not None:
            capture.writes[path] = text
            capture.touched.add(path)
            return
        seen = getattr(self._local, "seen", None)
        base = seen.get(Path(path), _UNREAD) if seen is not None else _UNREAD
        result = self._put(path, text, base)
        if seen is not None:
            seen[Path(path)] = result.text

    def write_text(self, path: Path, text: str) -> None:
        """Write a file beside the queue — the listener's ``answered/`` sidecar —
        with the queue files' discipline: under :meth:`lock`, after reading it
        with :meth:`read_text`, and never over an edit made in between."""
        self._write(Path(path), text)

    def _put(self, path: Path, text: str, base: object = _UNREAD) -> _PutResult:
        """Write *text* to *path* without discarding a change made meanwhile.

        *base* is the text *text* was computed from — the file as this store
        last read it under the lock, ``None`` if it did not exist — or
        :data:`_UNREAD`.  Somebody who takes no lock (a session's editor, a
        human) may have written the file since; the store lock cannot stop
        that.  So, in rounds:

        1. Look at the file.  If it differs from *base*, the difference is the
           other writer's change, merged with this one entry by entry
           (:meth:`_merge_edit`: the other writer's text is kept byte for byte,
           this write's entries are taken into it).  Two changes that cannot be
           merged raise :class:`ConcurrentEditError`; nothing is written.
        2. Swap the result in only if the file still holds what step 1 saw
           (:func:`_install`).  If it does not, the other writer's file is
           left in place, untouched, and the round starts again.

        So a queue file always ends up holding every change, or the other
        writer's own file — never a copy of it — and a loud error.  Never this
        write's text over an edit it did not see (hyppie-flow Q-626).
        """
        path = Path(path)
        rel = self.rel_path(path)
        for _ in range(_PUT_ROUNDS):
            current_bytes = _read_bytes(path)
            try:
                current = _decode(current_bytes)
            except UnicodeDecodeError as exc:
                if base is _UNREAD:
                    raise QuestionsStoreError(
                        f"{rel} is not valid UTF-8 ({exc}); nothing was written to it"
                    ) from exc
                raise ConcurrentEditError(
                    path,
                    f"{rel} was changed by another writer to text that is not valid "
                    f"UTF-8 ({exc}); it is left as it is, and nothing was written to it",
                ) from exc
            if base is _UNREAD:
                base = current
            merged = current != base
            want = self._merge_edit(path, base, current, text) if merged else text  # type: ignore[arg-type]
            if current == want:
                return _PutResult(False, merged, want)
            if _install(path, want.encode("utf-8"), current_bytes):
                if merged:
                    logger.warning(
                        "%s was changed by another writer during this write; the change "
                        "is kept and merged with this one", rel,
                    )
                return _PutResult(True, merged, want)
        raise ConcurrentEditError(
            path,
            f"{rel} kept changing while this write tried to install it ({_PUT_ROUNDS} "
            "times); the other writer's text is in the file, and nothing of this "
            "write was written",
        )

    def _merge_edit(self, path: Path, base: str | None, edited: str | None, ours: str) -> str:
        """Another writer turned *base* into *edited*; this write, into *ours*.

        Returns the merge, or raises :class:`ConcurrentEditError`.  The same
        entry-by-entry merge ``questions_git`` uses for an upstream's copy,
        with the other writer's text in the role that is kept byte for byte:
        it is the file a human is looking at.
        """
        rel = self.rel_path(path)
        if edited is None:
            raise ConcurrentEditError(
                path, f"{rel} was removed while it was being written; nothing was written to it",
            )
        if base is not None and base.endswith("\n") and not edited.endswith("\n"):
            # An editor that saves in place, caught mid-save: what is there is
            # only the start of its text.  Merging that would keep half an edit.
            raise ConcurrentEditError(
                path,
                f"{rel} was being saved by another writer (it does not end with a "
                "newline yet); it is left to that writer, and nothing was written to it",
            )
        if path == self.claims_path:
            merged = merge_ledger_text(edited, base, ours, self.claim_line_re())
            why = "the same id is claimed differently by the two"
        else:
            merged = merge_queue_text(edited, base, ours, self.fmt)
            why = _describe_overlap(edited, base, ours, self.fmt) if merged is None else ""
        if merged is None:
            raise ConcurrentEditError(
                path,
                f"{rel} was changed by another writer while this one was writing it, and "
                f"the two changes cannot be merged entry by entry ({why}). The other "
                "writer's text is kept; this change was not written to the file.",
            )
        return merged

    # ── composition (invariant 6: frame only) ──

    def compose_entry(
        self,
        *,
        qid: str,
        title: str,
        body: str = "",
        options: Sequence[str] = (),
        tags: Sequence[str] = (),
        routed_to: str | None = None,
    ) -> str:
        """Render one entry: frame plus the caller's ``body`` verbatim.

        The frame is heading, id, status token, tags, rendered options and the
        routing line — nothing else (brd D3, invariant 6).  A future field
        belongs in ``body``, which is passed through untouched.
        """
        clean_tags = [_sanitise_heading_field(tag) for tag in tags]
        rendered_tags = "".join(f"  [{tag}]" for tag in clean_tags if tag)
        try:
            heading = self.fmt.heading.format(
                id=qid,
                title=_sanitise_heading_field(title),
                status=self.fmt.open_status,
                tags=rendered_tags,
            )
        except (KeyError, IndexError, ValueError) as exc:
            raise QuestionsStoreError(f"heading template is not renderable: {exc}") from exc

        lines: list[str] = [heading, ""]

        body_lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        while body_lines and body_lines[-1].strip() == "":
            body_lines.pop()
        while body_lines and body_lines[0].strip() == "":
            body_lines.pop(0)
        if body_lines:
            lines.extend(body_lines)
            lines.append("")

        clean_options = [_sanitise_inline(option) for option in options]
        clean_options = [option for option in clean_options if option]
        if clean_options:
            lines.append("**Options:**")
            for index, option in enumerate(clean_options, start=1):
                lines.append(f"{index}. {option}")
            lines.append("")

        alias = _sanitise_inline(routed_to or "").lstrip("@")
        if alias:
            lines.append(f"**Routed to:** @{alias}")
            lines.append("")

        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines)

    # ── mutations ──

    def create_entry(
        self,
        *,
        title: str,
        body: str = "",
        role: str | None = None,
        options: Sequence[str] = (),
        tags: Sequence[str] = (),
        routed_to: str | None = None,
        path: Path | None = None,
        qid: str | None = None,
    ) -> NewEntry:
        """Allocate an id, compose the entry and append it — all under the lock.

        The critical section spans [scan → allocate → compose → append → fsync]
        so ``max + 1`` cannot be observed twice by two writers.

        *qid* asks for a specific id instead of the next one.  It is accepted
        only if the claims ledger holds it and nothing uses it yet (epic 46
        D11) — an explicit id that was never claimed is exactly how two
        sessions end up with the same one.
        """
        target = path if path is not None else self.queue_file_for_role(role)
        if target is None:
            raise QuestionsStoreError(
                f"role {role!r} has no queue file in [questions.queue]; it is chat-only"
            )

        with self.lock():
            if qid is not None:
                qid = self._check_claimed_id(qid)
            else:
                qid = format_id(self.fmt, self._max_number() + 1)
            entry_text = self.compose_entry(
                qid=qid,
                title=title,
                body=body,
                options=options,
                tags=tags,
                routed_to=routed_to,
            )

            existing = self._read_lines(target)
            kept: list[str] = list(existing) if existing is not None else []
            suffix = _eol_suffix(kept)
            while kept and kept[-1].strip() == "":
                kept.pop()
            if kept:
                kept.append("" + suffix)  # exactly one blank line between entries
            kept.extend(line + suffix for line in entry_text.split("\n"))
            kept.append("")               # the file's trailing newline
            self._write(target, "\n".join(kept))

        return NewEntry(
            qid=qid,
            path=target,
            rel_path=self.rel_path(target),
            workspace_id=self.workspace_id,
        )

    def mark_dispatched(
        self,
        qid: str,
        message_id: int,
        *,
        rel_path: str | None = None,
        role: str | None = None,
        dispatched_at: str | None = None,
    ) -> ApplyResult:
        """Record the Telegram message id on the entry (brd §6.1 step 5).

        Idempotent: a second call replaces the existing ``**Dispatched:**``
        line rather than adding another.
        """
        stamp = dispatched_at or _utc_now()
        marker = f"**Dispatched:** {stamp} · relay #{int(message_id)}"

        with self.lock():
            located = self._locate(qid, rel_path=rel_path, role=role)
            if located.result is not ApplyResult.APPLIED:
                return located.result
            assert located.path is not None and located.lines is not None and located.entry is not None

            lines = list(located.lines)
            entry = located.entry
            for index in range(entry.start + 1, entry.end):
                if lines[index].lstrip().startswith("**Dispatched:**"):
                    if lines[index] == marker:
                        return ApplyResult.APPLIED
                    lines[index] = marker + ("\r" if lines[index].endswith("\r") else "")
                    self._write(located.path, "\n".join(lines))
                    return ApplyResult.APPLIED

            lines = _insert_before_boundary(lines, entry, [marker])
            self._write(located.path, "\n".join(lines))
            return ApplyResult.APPLIED

    def apply_answer(
        self,
        qid: str,
        answer_text: str,
        answered_by: str,
        message_id: int,
        *,
        rel_path: str | None = None,
        role: str | None = None,
        answered_at: str | None = None,
        option_idx: int | None = None,
    ) -> ApplyResult:
        """Write a human's answer into the entry (architecture §3.5).

        Flips the status token in place — preserving any free text after it —
        and inserts the rendered ``answer_template`` before the entry's
        boundary.  Moves nothing and deletes nothing: archival is a workspace
        action (brd §9).

        Idempotent on *message_id*: an answer block already citing it makes the
        call a no-op that returns :attr:`ApplyResult.ALREADY` (invariant 3,
        epic 51 D5).  ``not_found`` and ``conflict`` are normal outcomes routed
        to ``pending`` by the caller, never exceptions.

        **An answer flips the status only from the open word** (epic 46 D5).
        If the entry is withdrawn, or carries any other status — resolved by
        hand, ``[SUPERSEDED by Q-269]`` — the heading is left exactly as it is,
        the answer is still written under the entry with a one-line note, and
        the result is :attr:`ApplyResult.LATE`.  Nothing a human said is ever
        dropped, and no status a human set is ever overwritten.

        A button answer (*option_idx* given) is recorded as the full option
        text when :func:`_resolve_button_answer` can prove which option it is
        (epic 51 D8); :meth:`resolve_answer_text` returns what that would be.
        """
        stamp = answered_at or _utc_now()

        with self.lock():
            located = self._locate(qid, rel_path=rel_path, role=role, message_id=message_id)
            if located.result is not ApplyResult.APPLIED:
                # not_found, conflict, or ALREADY: located by an existing marker.
                return located.result
            assert located.entry is not None
            assert located.path is not None and located.lines is not None

            entry = located.entry
            lines = list(located.lines)

            withdrawn = _has_withdrawn_marker(lines, entry)
            is_open = entry.status == self.fmt.open_status.lower()
            late = withdrawn or (entry.status is not None and not is_open)

            if entry.status_token is not None and not late:
                token = entry.status_token
                heading = lines[entry.start]
                lines[entry.start] = (
                    heading[: token.start] + self.fmt.resolved_status + heading[token.end:]
                )
            # No status bracket → nothing to flip.  Rule 6: a non-conforming
            # heading is never repaired, so no token is invented here.

            block = render_answer_block(
                self.fmt,
                qid=qid,
                answer_text=_resolve_button_answer(lines, entry, answer_text, option_idx),
                answered_by=answered_by,
                message_id=int(message_id),
                answered_at=stamp,
            )
            if late:
                found = entry.status or self.fmt.withdrawn_status
                note = (
                    f"**Late answer** — recorded after this entry was marked "
                    f"[{found}]; status unchanged."
                )
                # After the idempotency marker, before the template's own lines.
                block = [block[0], note, "", *block[1:]]
            lines = _insert_before_boundary(lines, entry, block)
            self._write(located.path, "\n".join(lines))
            return ApplyResult.LATE if late else ApplyResult.APPLIED

    def resolve_answer_text(
        self,
        qid: str,
        answer_text: str,
        option_idx: int | None,
        *,
        rel_path: str | None = None,
        role: str | None = None,
    ) -> str:
        """The text :meth:`apply_answer` would record for this answer.

        Read-only.  For a caller that must know the resolved answer text —
        the full option when *option_idx* names a button — without parsing a
        queue file itself (epic 23 invariant 5; its one chat-facing consumer,
        the listener's Telegram finalize, was retired in 57-05).  Anything that
        cannot be located returns *answer_text* unchanged.
        """
        if option_idx is None:
            return answer_text
        with self.lock():
            located = self._locate(qid, rel_path=rel_path, role=role)
            if located.result is not ApplyResult.APPLIED:
                return answer_text
            assert located.entry is not None and located.lines is not None
            return _resolve_button_answer(located.lines, located.entry, answer_text, option_idx)

    # ── withdrawal (epic 46 architecture §3.2) ──

    def withdraw(
        self,
        qid: str,
        reason: str,
        *,
        withdrawn_by: str = "",
        rel_path: str | None = None,
        role: str | None = None,
        withdrawn_at: str | None = None,
    ) -> WithdrawResult:
        """Mark an open question as withdrawn, with the reason.

        Flips the status token to the withdrawn word and inserts a
        ``<!-- withdrawn -->`` block before the entry's boundary.  Only an
        **open** entry can be withdrawn: an answered one reports ``not_open``
        with the status it carries and is left alone (D4).  A second call on a
        withdrawn entry is ``already_withdrawn`` and writes nothing.

        The reason is escaped exactly like an answer, so it cannot forge a
        heading, a status token or either marker.
        """
        stamp = withdrawn_at or _utc_now()

        with self.lock():
            located = self._locate(qid, rel_path=rel_path, role=role)
            if located.result is ApplyResult.CONFLICT:
                return WithdrawResult(WithdrawOutcome.CONFLICT, qid=qid)
            if located.result is not ApplyResult.APPLIED or located.entry is None:
                return WithdrawResult(WithdrawOutcome.NOT_FOUND, qid=qid)
            assert located.path is not None and located.lines is not None

            entry = located.entry
            lines = list(located.lines)
            common = dict(
                qid=entry.qid,
                title=_entry_title(entry, self.fmt),
                rel_path=self.rel_path(located.path),
                message_id=_dispatched_message_id(lines, entry),
            )

            if _has_withdrawn_marker(lines, entry):
                return WithdrawResult(
                    WithdrawOutcome.ALREADY_WITHDRAWN, status=entry.status, **common
                )
            if entry.status_token is None or entry.status != self.fmt.open_status.lower():
                return WithdrawResult(WithdrawOutcome.NOT_OPEN, status=entry.status, **common)

            token = entry.status_token
            heading = lines[entry.start]
            lines[entry.start] = (
                heading[: token.start] + self.fmt.withdrawn_status + heading[token.end:]
            )

            who = _sanitise_inline(withdrawn_by)
            header = f"**Withdrawn:** {_sanitise_inline(stamp)}"
            if who:
                header += f" · {who}"
            block = [WITHDRAWN_MARKER, header]
            if reason.strip():
                block += ["", *escape_answer_text(reason, self.fmt)]
            lines = _insert_before_boundary(lines, entry, block)
            self._write(located.path, "\n".join(lines))
            return WithdrawResult(
                WithdrawOutcome.WITHDRAWN,
                status=self.fmt.withdrawn_status.lower(),
                **common,
            )

    # ── claims ledger (epic 46 architecture §3.4) ──

    def claim_line_re(self) -> re.Pattern[str]:
        """Matches a ledger line: a list item that starts with a well-formed id."""
        spec = _parse_id_template(self.fmt.id) or _parse_id_template(DEFAULT_ID)
        assert spec is not None
        return re.compile(r"^\s{0,3}[-*+]\s+" + _id_body(spec) + _ID_TAIL)

    def claimed_ids(self) -> dict[tuple[int, str], str]:
        """``{(number, variant): line}`` for every id in the ledger.

        Only an id at the start of a list item counts; prose that mentions an
        id reserves nothing.  A missing or unreadable ledger is an empty one —
        it must never stop a question being asked.
        """
        try:
            lines = self._read_lines(self.claims_path)
        except QuestionsStoreError:
            return {}
        if lines is None:
            return {}
        claim_re = self.claim_line_re()
        claimed: dict[tuple[int, str], str] = {}
        for line in lines:
            m = claim_re.match(line)
            if m is not None:
                claimed[(int(m.group("num")), (m.group("var") or "").lower())] = line
        return claimed

    def claim(
        self,
        count: int = 1,
        *,
        note: str = "",
        claimed_by: str = "",
        claimed_at: str | None = None,
    ) -> list[str]:
        """Reserve the next *count* ids in the ledger and return them.

        For a question a session files by hand: the id is taken here, on the
        queue's own branch, before the entry exists anywhere.  Allocation
        reads the ledger, so a claimed id is never handed out again.
        """
        count = int(count)
        if count < 1 or count > 50:
            raise QuestionsStoreError("claim: count must be between 1 and 50")
        stamp = _sanitise_inline(claimed_at or _utc_now())
        who = _sanitise_inline(claimed_by)
        clean_note = _sanitise_inline(note)

        with self.lock():
            first = self._max_number() + 1
            ids = [format_id(self.fmt, first + offset) for offset in range(count)]

            existing = self._read_lines(self.claims_path)
            if existing is None:
                kept = [
                    "# Question id claims",
                    "",
                    "<!-- One line per reserved id, written by `claude-questions --claim` and",
                    "     the questions MCP `claim` tool.  An id listed here is never",
                    "     allocated again; lines may be pruned once the entry exists. -->",
                    "",
                ]
                suffix = ""
            else:
                kept = list(existing)
                suffix = _eol_suffix(kept)
                while kept and kept[-1].strip() == "":
                    kept.pop()
            for token in ids:
                fields = [token, stamp]
                if who:
                    fields.append(who)
                if clean_note:
                    fields.append(clean_note)
                kept.append("- " + " · ".join(fields) + suffix)
            kept.append("")
            self._write(self.claims_path, "\n".join(kept))
        return ids

    def _check_claimed_id(self, qid: str) -> str:
        """Validate an explicit id for :meth:`create_entry`; return it normalised."""
        key = parse_id(self.fmt, qid)
        if key is None:
            raise QuestionsStoreError(f"{qid!r} is not a well-formed id for this workspace")
        if key not in self.claimed_ids():
            raise QuestionsStoreError(
                f"{qid} has not been claimed — claim it first "
                "(claude-questions --claim, or the claim tool), or omit id to have one allocated"
            )
        for entry in self.all_entries():
            if entry.key == key:
                raise QuestionsStoreError(
                    f"{qid} already heads an entry in {self.rel_path(entry.path) if entry.path else '?'}"
                )
        try:
            for path in self.answered_dir.glob("*.md"):
                if parse_id(self.fmt, path.stem) == key:
                    raise QuestionsStoreError(f"{qid} is already archived as {path.name}")
        except OSError:
            pass
        return format_id(self.fmt, key[0], key[1])

    # ── locating ──

    def _target_paths(self, rel_path: str | None, role: str | None) -> list[Path]:
        if rel_path:
            candidate = Path(rel_path).expanduser()
            return [candidate if candidate.is_absolute() else self.root / candidate]
        if role is not None:
            target = self.queue_file_for_role(role)
            return [target] if target is not None else []
        return self.queue_files()

    def _locate(
        self,
        qid: str,
        *,
        rel_path: str | None = None,
        role: str | None = None,
        message_id: int | None = None,
    ) -> _Located:
        """Find the single entry for *qid* (contract rule 5).

        Zero candidates → ``not_found``; two or more → ``conflict``, in the
        target file or across the queue set.  The store never picks.  With a
        *message_id*, a file already holding its answer marker → ``already``
        (and no entry): only :meth:`apply_answer` passes one.
        """
        key = parse_id(self.fmt, qid)
        if key is None:
            return _Located(ApplyResult.NOT_FOUND, None, None, None)

        matches: list[tuple[Path, list[str], Entry]] = []
        for path in self._target_paths(rel_path, role):
            lines = self._read_lines(path)
            if lines is None:
                continue
            if message_id is not None and _has_answer_marker(lines, message_id):
                # Already applied — idempotent success even if the file has
                # since grown an ambiguity (invariant 3 outranks rule 5 here:
                # the work is provably done, so there is nothing to guess).
                return _Located(ApplyResult.ALREADY, path, lines, None)
            for entry in parse_entries(lines, self.fmt, path):
                if entry.key == key:
                    matches.append((path, lines, entry))

        if len(matches) == 1:
            path, lines, entry = matches[0]
            return _Located(ApplyResult.APPLIED, path, lines, entry)
        if len(matches) > 1:
            return _Located(ApplyResult.CONFLICT, None, None, None)
        return _Located(ApplyResult.NOT_FOUND, None, None, None)


@dataclass(frozen=True)
class _Located:
    result: ApplyResult
    path: Path | None
    lines: list[str] | None
    entry: Entry | None


def _eol_suffix(lines: Sequence[str]) -> str:
    """``"\r"`` when the file is CRLF-dominant, else ``""``.

    Lines are kept exactly as read (a CRLF file's lines still carry their
    trailing ``\r``), so only *newly inserted* lines need the terminator
    appended for the rewrite to stay consistent with the file it edits.
    """
    terminated = max(len(lines) - 1, 0)
    if not terminated:
        return ""
    crlf = sum(1 for line in lines if line.endswith("\r"))
    return "\r" if crlf * 2 > terminated else ""


def _has_answer_marker(lines: Sequence[str], message_id: int) -> bool:
    """True when some line *is* the answer marker for *message_id*.

    Anchored at line start on purpose: an answer whose text happens to contain
    ``<!-- answer:99 -->`` mid-line cannot make a later, different answer look
    already-applied.

    **Precondition:** ``message_id`` must be unique per qid *within the file*
    being searched.  If two different qids in the same file shared a
    ``message_id``, applying the second answer would incorrectly be reported as
    already done.  This precondition is guaranteed by the relay architecture:
    one relay message carries exactly one qid, so no two entries in the same
    queue file can share a ``message_id``.  23-05 additionally narrows the
    search to a single ``rel_path`` from the index, further reducing the
    (already-impossible) window.
    """
    wanted = str(int(message_id))
    for line in lines:
        m = ANSWER_MARKER_RE.match(line)
        if m is not None and m.group(1) == wanted:
            return True
    return False


def _has_withdrawn_marker(lines: Sequence[str], entry: Entry) -> bool:
    """True when the withdrawal marker sits inside *entry*'s own line range.

    Scoped to the entry on purpose: one withdrawn question must not make its
    neighbours in the same file look withdrawn.
    """
    return any(
        WITHDRAWN_MARKER_RE.match(lines[index].rstrip("\r"))
        for index in range(entry.start + 1, min(entry.end, len(lines)))
    )


def _dispatched_message_id(lines: Sequence[str], entry: Entry) -> int | None:
    """The relay message id on the entry's ``**Dispatched:**`` line, if any."""
    found: int | None = None
    for index in range(entry.start + 1, min(entry.end, len(lines))):
        m = DISPATCHED_RE.match(lines[index])
        if m is not None:
            found = int(m.group(2))
    return found


def _entry_title(entry: Entry, fmt: QuestionsFormat) -> str:
    """The heading text without its id, brackets and separator — display only."""
    text = entry.heading.rstrip("\r")
    hm = _entry_heading_re(fmt.level).match(text)
    if hm is not None:
        text = text[hm.end():]
    im = _id_start_re(fmt).match(text)
    if im is not None:
        text = text[im.end():]
    text = re.sub(r"\[[^\]\n]*\]", "", text)
    return re.sub(r"^[\s—–:-]+", "", text).strip()


def _insert_before_boundary(
    lines: Sequence[str],
    entry: Entry,
    block: Sequence[str],
) -> list[str]:
    """Insert *block* at the end of *entry*, before its boundary (rule 4).

    Trailing blank lines that separate this entry from the next are kept where
    they are, so the diff contains only the inserted lines.
    """
    result = list(lines)
    suffix = _eol_suffix(result)
    index = entry.end
    while index > entry.start + 1 and result[index - 1].strip() == "":
        index -= 1
    inserted = [line + suffix for line in ["", *block]]
    return result[:index] + inserted + result[index:]


# ── Entry points ──────────────────────────────────────────────────────────────


def open_store(
    workspace_dir: str | os.PathLike[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    roles_path: Path | None = None,
) -> QuestionsStore | None:
    """Load config, resolve the anchor and return a store — or ``None``.

    ``None`` means the workspace declares no ``[questions]`` section, and is
    the whole of state.md invariant 9: with no store there is no entry point to
    call, so nothing is read, nothing is created and nothing raises.  Callers
    check for ``None`` once instead of guarding every operation.
    """
    config = load_questions_config(str(workspace_dir), roles_path=roles_path)
    if config is None:
        return None
    anchor = resolve_anchor(cwd if cwd is not None else workspace_dir, config)
    return QuestionsStore(config, anchor.root)


def store_for_root(config: QuestionsConfig, root: str | os.PathLike[str]) -> QuestionsStore:
    """Build a store against an already-resolved root.

    The listener re-resolves the anchor at apply time from the index's
    ``workspace_id`` + anchor mode (invariant 7) and hands the result in here.
    """
    return QuestionsStore(config, Path(root))
