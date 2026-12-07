#!/usr/bin/env python3
"""Index + runtime for the async-questions listener (epic 23).

Two halves, one module by design:

* **The index** (23-04) — the on-disk shape of ``~/.claude/async_questions.json``
  and the sole reader/writer helpers that the ``questions`` MCP server and the
  listener both import.  State.md invariant 5 applies to this index as much as
  to the queue files: **one module parses it; nobody else hand-parses the
  JSON**.
* **The listener runtime** (23-05) — config, the long-poll loop, the apply
  pipeline, the pending-retry pass with its sidecar fallback, and the status
  file.  ``.claude/bin/questions-listen`` is process lifecycle only.

23-04 created this module and owns ``messages``; 23-05 extends it and owns
``watermark``/``watermarks`` and ``pending``.  The reader/writer semantics
23-04 depends on (:func:`read_index`, :func:`write_index`,
:func:`add_message_entry`, :func:`count_pending`) are unchanged.

On-disk shape (architecture.md §5):

.. code-block:: json

    {
      "watermark": 4192,
      "messages": {
        "4187": {
          "workspace_id": "hyppie-flow",
          "anchor": "repo",
          "root": "/data/sync/work/natasha/hyppie-flow",
          "rel_path": "docs/questions/for-product-lead.md",
          "qid": "Q-042",
          "role": "hpl",
          "created_at": "2026-08-26T14:02:11Z"
        }
      },
      "pending": [
        {
          "message_id": 4187,
          "answer": "...",
          "attempts": 3,
          "first_failed_at": "...",
          "last_attempt_at": "...",
          "last_error": "id not found",
          "answered_at": "...",
          "token_fp": "9f2c1ab0c4d5e6f7"
        }
      ],
      "watermarks": { "9f2c1ab0c4d5e6f7": 4192 },
      "seq_watermarks": { "9f2c1ab0c4d5e6f7": 1287 }
    }

``watermarks`` (23-05) is the per-feed watermark keyed by installation-token
fingerprint; ``watermark`` mirrors the primary feed's value.  See :class:`Index`.

``seq_watermarks`` (epic 51) is the per-feed **answer** cursor: the highest
``answer_seq`` this feed has accounted for.  The relay numbers a row when it
*becomes* answered, so this cursor follows answer order, where the id
watermark follows question order and cannot see an old question answered
after a newer one (the epic 51 incident).  Absent means ``0``.

**The reconcile pass** (epic 51 architecture §6) is the safety net beside the
feed, independent of either cursor.  Once after the first poll and then every
``[questions_listen] reconcile_interval`` seconds (default 3600; ``0`` turns it
off; any other value is at least 60), the listener takes every index entry
with a ``qid``, no ``outcome``, no ``pending`` record and no sidecar citing it,
and asks the relay about that one message: ``GET /v1/messages/{id}/answer?wait=0``
on the entry's own feed (``token_fp``; an entry without one tries each feed, a
404 meaning "another installation's", and records the feed that knew it).  An
``answered`` row goes through the same pipeline as a feed row; ``cancelled`` /
``expired`` are recorded with no queue write and no edit; every feed 404ing
records ``missing``; ``open`` or a relay that cannot be reached changes nothing
until the next pass.  Reconcile **moves no watermark** (it is not a feed), and
its limits are those of its input: it covers **index entries only**, never a row
the index never knew (a permission prompt, a lost index; ``--reindex`` rebuilds
those entries first), and a lost answer waits up to one interval.
``claude-questions --apply-relay ID [--force]`` runs the same steps for one
message id, at once (:meth:`Listener.apply_relay`).

A ``messages`` entry may also carry, all optional and omitted when unset (epic
51 architecture §4): ``outcome`` (``applied`` | ``late`` | ``acked`` |
``cancelled`` | ``expired`` | ``missing``) and ``closed_at``, final once written
(from the feed, in the same locked write as the watermark advance); and ``token_fp``,
the fingerprint (never the token) of the installation that sent the message.

An entry with **no ``qid``** is an ack-notification: the listener finalises the
Telegram message but writes nothing to any file (brd D7, invariant 10).

Lock protocol: ``flock`` + tmp + ``os.replace`` — the same discipline
``permission_state_store.py`` uses for its JSONL files and
``questions_store.py`` uses for queue files.

Public API — index (23-04)
-------------------------
INDEX_PATH         — default path for the shared index
IndexEntry         — one ``messages`` entry (``qid`` is None for ack-notifs)
PendingApply       — one item in ``pending``
read_index         — read + parse (returns empty default if absent)
write_index        — atomic replace under ``flock``
add_message_entry  — convenience: read → update ``messages`` → write
count_pending      — read the ``pending`` list length (cheap, no lock needed)

Public API — runtime (23-05)
----------------------------
mutate_index       — read → mutate → write, the whole of it under ``flock``
feed_watermark     — this feed's watermark (``watermarks`` is the truth)
feed_seq_watermark — this feed's answer cursor (``seq_watermarks``, epic 51)
ListenConfig       — the feeds to poll, plus optional ``[questions_listen]`` tuning
load_listen_config — parse ``~/.config/claude-tg-relay/config.toml``
listener_enabled   — the installer sub-toggle (informational; nothing gates on it)
Listener           — the loop: poll → apply → PATCH → advance the watermark,
                     the reconcile pass, and ``apply_relay`` (``--apply-relay``)
resolve_target     — re-resolve a workspace **now** from the index entry (inv. 7)
acquire_single_instance — ``flock`` on the listener lock; None when one runs
read_status / format_status — what ``--status`` prints without the lock
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import html
import json
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import tempfile
import time

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # pragma: no cover - exercised only on Python 3.9/3.10
    import tomli as tomllib  # type: ignore[no-redef]

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# Sibling hook modules must import regardless of the caller's cwd or sys.path:
# ``questions-listen`` runs from ``~/.local/bin`` and the MCP server from the
# checkout, and both land this file beside ``questions_store.py``.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import questions_git as qg  # noqa: E402
import questions_store as qs  # noqa: E402
import roles_config  # noqa: E402

logger = logging.getLogger("questions_listen")


# ── Paths ─────────────────────────────────────────────────────────────────────

INDEX_PATH = Path.home() / ".claude" / "async_questions.json"

#: Sibling flock file so concurrent reads do not corrupt a write in progress.
_LOCK_PATH = Path.home() / ".claude" / "async_questions.json.lock"


# ── Data shapes ───────────────────────────────────────────────────────────────


#: Seconds an ``on_applied`` hook may run before its process group is killed.
ON_APPLIED_TIMEOUT_S = 10

#: The terminal outcomes an index entry can record (epic 51 architecture §4).
#: ``applied``/``late``/``acked`` are written by the listener's terminal
#: writes; ``cancelled``/``expired``/``missing`` by the reconcile pass.
ENTRY_OUTCOMES = ("applied", "late", "acked", "cancelled", "expired", "missing")


def _opt_str(value: Any) -> str | None:
    """An optional string field: absent, empty or ``null`` all read as ``None``."""
    return str(value) if value else None


def _opt_int(value: Any) -> int | None:
    """An optional integer field: absent, ``null`` or non-numeric read as ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class IndexEntry:
    """One entry in the ``messages`` dict (keyed by relay message_id string).

    ``qid`` is ``None`` for ack-notifications: the listener sees a ``None``
    and finalises the Telegram message without touching any queue file.

    ``outcome``, ``closed_at`` and ``token_fp`` (epic 51) are optional and
    omitted from :meth:`to_dict` when ``None``, so an entry written before them
    still loads, and an older reader — which ignores keys it does not know —
    still loads an entry written with them.

    * ``outcome`` — one of :data:`ENTRY_OUTCOMES`.  When a feed row settles it,
      written in the same locked write as the watermark advance; **final once
      written** (epic 51 invariant 4).  An entry with an outcome is never applied or finalized
      again (``process_answer`` step 1b).
    * ``closed_at`` — UTC ISO-8601, when the outcome was recorded.
    * ``token_fp`` — the :func:`token_fingerprint` (never the token) of the
      installation that sent the message, i.e. the feed its answer arrives on.
    """

    workspace_id: str
    anchor: str        # "repo" | "worktree" | "path"
    root: str          # absolute path to the resolved anchor root
    rel_path: str      # queue-file path relative to ``root``
    qid: str | None    # None → ack-notification only, no file write
    role: str | None   # role_id that was targeted
    created_at: str    # UTC ISO-8601
    outcome: str | None = None
    closed_at: str | None = None
    token_fp: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "workspace_id": self.workspace_id,
            "anchor": self.anchor,
            "root": self.root,
            "rel_path": self.rel_path,
            "created_at": self.created_at,
        }
        if self.qid is not None:
            d["qid"] = self.qid
        if self.role is not None:
            d["role"] = self.role
        if self.outcome is not None:
            d["outcome"] = self.outcome
        if self.closed_at is not None:
            d["closed_at"] = self.closed_at
        if self.token_fp is not None:
            d["token_fp"] = self.token_fp
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "IndexEntry":
        return cls(
            workspace_id=str(d.get("workspace_id", "")),
            anchor=str(d.get("anchor", "repo")),
            root=str(d.get("root", "")),
            rel_path=str(d.get("rel_path", "")),
            qid=d.get("qid") or None,
            role=d.get("role") or None,
            created_at=str(d.get("created_at", "")),
            outcome=_opt_str(d.get("outcome")),
            closed_at=_opt_str(d.get("closed_at")),
            token_fp=_opt_str(d.get("token_fp")),
        )


@dataclass
class PendingApply:
    """A failed answer-apply that the listener retries on each wake.

    Architecture §5.1: a failed apply is kept in ``pending`` and retried with
    backoff.  After a configurable number of attempts the answer is written to
    ``<dir>/answered/<qid>.md`` as a sidecar and dropped from ``pending``.

    ``answered_at``, ``last_attempt_at`` and ``token_fp`` were added by 23-05
    and are all optional: an entry written without them still parses, and the
    retry pass treats a missing ``last_attempt_at`` as "due now".  ``token_fp``
    is the **fingerprint** of the installation token whose feed carried the
    answer — never the token itself — so a retry knows which relay client to
    finalise the Telegram message with.  ``option_idx`` (epic 51 D8, optional)
    is the button index the relay reported, so a retry resolves the full option
    text as the first attempt would; absent means a text reply.
    ``escalated`` (57-02, optional) is the feed's copy marker, so a retry and
    the sidecar attribute the answer exactly as the first attempt would have;
    absent means an unmarked answer.
    """

    message_id: int
    answer: str
    attempts: int = 0
    first_failed_at: str = ""
    last_error: str = ""
    answered_at: str = ""
    last_attempt_at: str = ""
    token_fp: str = ""
    option_idx: int | None = None
    escalated: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "message_id": self.message_id,
            "answer": self.answer,
            "attempts": self.attempts,
            "first_failed_at": self.first_failed_at,
            "last_error": self.last_error,
            "answered_at": self.answered_at,
            "last_attempt_at": self.last_attempt_at,
            "token_fp": self.token_fp,
        }
        if self.option_idx is not None:
            # Omitted for a text reply, so its pending record is unchanged.
            out["option_idx"] = self.option_idx
        if self.escalated:
            # Omitted for an unmarked answer, so old records serialize
            # byte-identically (P0-5, the same rule as the relay's feed key).
            out["escalated"] = True
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PendingApply":
        return cls(
            message_id=int(d.get("message_id", 0)),
            answer=str(d.get("answer", "")),
            attempts=int(d.get("attempts", 0)),
            first_failed_at=str(d.get("first_failed_at", "")),
            last_error=str(d.get("last_error", "")),
            answered_at=str(d.get("answered_at", "")),
            last_attempt_at=str(d.get("last_attempt_at", "")),
            token_fp=str(d.get("token_fp", "")),
            option_idx=_opt_int(d.get("option_idx")),
            escalated=bool(d.get("escalated")),
        )


@dataclass
class Index:
    """The full parsed index.

    ``watermark`` is the relay message_id up to which all answers have been
    applied (or moved to ``pending``).  23-05 advances it after every
    terminal outcome for an answer — never on a bare read (invariant 2).
    23-04 never touches it.

    **Why two watermark fields.**  The answer feed is *installation*-scoped and
    a machine can hold more than one installation token (``[roles]`` in
    ``config.toml`` binds a role to its own token), so there is one feed — and
    one watermark — per distinct token.  ``watermarks`` maps a token
    *fingerprint* (never the token) to that feed's watermark and is the single
    source of truth; ``watermark`` mirrors the **primary** feed's value so the
    architecture §5 shape and ``--status`` stay truthful in the ordinary
    single-token case.  Read a feed's position with :func:`feed_watermark` and
    write it with :func:`set_feed_watermark`; nothing else should touch either
    field.

    **The answer cursor** (epic 51).  ``seq_watermarks`` maps the same feed
    fingerprints to the highest relay ``answer_seq`` accounted for.  Optional
    on read (absent → ``{}``, and a missing feed → ``0``, a full replay that is
    safe because applies are idempotent).  Read it with
    :func:`feed_seq_watermark`, write it with :func:`set_feed_seq_watermark`.
    It has no top-level mirror.
    """

    watermark: int = 0
    messages: dict[str, IndexEntry] = field(default_factory=dict)
    pending: list[PendingApply] = field(default_factory=list)
    watermarks: dict[str, int] = field(default_factory=dict)
    seq_watermarks: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "watermark": self.watermark,
            "messages": {k: v.to_dict() for k, v in self.messages.items()},
            "pending": [p.to_dict() for p in self.pending],
            "watermarks": dict(self.watermarks),
            "seq_watermarks": dict(self.seq_watermarks),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Index":
        messages: dict[str, IndexEntry] = {}
        for k, v in d.get("messages", {}).items():
            if isinstance(v, dict):
                messages[str(k)] = IndexEntry.from_dict(v)
        pending: list[PendingApply] = []
        for p in d.get("pending", []):
            if isinstance(p, dict):
                pending.append(PendingApply.from_dict(p))
        return cls(
            watermark=int(d.get("watermark", 0)),
            messages=messages,
            pending=pending,
            watermarks=_int_map(d.get("watermarks", {})),
            seq_watermarks=_int_map(d.get("seq_watermarks", {})),
        )


def _int_map(raw: Any) -> dict[str, int]:
    """A ``{fingerprint: int}`` map; a malformed value is dropped, not fatal."""
    out: dict[str, int] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                out[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
    return out


# ── Lock + atomic I/O ─────────────────────────────────────────────────────────


def _flock_ex(path: Path):
    """Return a context manager that holds an exclusive flock on *path*.

    Usage::

        with _flock_ex(lock_path) as fh:
            ...  # exclusive section

    The yielded file handle is kept open and locked for the duration.
    """

    @contextlib.contextmanager
    def _cm():
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield fh
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    return _cm()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write *data* to *path* atomically (tmp + ``os.replace``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Sync the directory entry.
    try:
        dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# ── Public readers / writers ──────────────────────────────────────────────────


def read_index(path: Path | None = None) -> Index:
    """Read and parse the index from *path* (default ``INDEX_PATH``).

    Returns an empty ``Index`` when the file does not exist or is unreadable.
    Never raises on missing/corrupt files — callers depend on a usable default.
    """
    target = path if path is not None else INDEX_PATH
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return Index()
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            return Index()
        return Index.from_dict(d)
    except (json.JSONDecodeError, ValueError):
        return Index()


def write_index(index: Index, path: Path | None = None) -> None:
    """Write *index* atomically.  Caller must hold the flock."""
    target = path if path is not None else INDEX_PATH
    _atomic_write_json(target, index.to_dict())


def add_message_entry(
    message_id: int,
    entry: IndexEntry,
    *,
    path: Path | None = None,
    lock_path: Path | None = None,
) -> None:
    """Read → insert/update ``messages[message_id]`` → write, under flock.

    Safe for concurrent callers: the flock serialises the read-modify-write.
    """
    target = path if path is not None else INDEX_PATH
    lpath = lock_path if lock_path is not None else _LOCK_PATH

    with _flock_ex(lpath):
        idx = read_index(target)
        idx.messages[str(message_id)] = entry
        write_index(idx, target)


def count_pending(path: Path | None = None) -> int:
    """Return the length of the ``pending`` list (no lock needed for a count).

    Reads the file once without holding the write lock — fine for a snapshot.
    """
    return len(read_index(path).pending)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ═══════════════════════════════════════════════════════════════════════════════
# 23-05 — the listener runtime
#
# Everything below is the resident half of the epic: with no session running and
# no AI in the loop, turn an answer given in Telegram into a resolved entry in a
# workspace file.  ``.claude/bin/questions-listen`` is process lifecycle only and
# calls into here.
#
# The properties that make it correct, all load-bearing:
#
#   * **Invariant 2** — the watermarks (both: the id watermark and, epic 51,
#     the ``answer_seq`` cursor) advance only after a *terminal* outcome
#     (applied, or moved to ``pending``), never on a bare read.  The advance and
#     the terminal record — the ``pending`` change and the entry's ``outcome`` —
#     are one atomic index write (:meth:`Listener._terminal`), so a crash cannot
#     leave one without the other.
#   * **Invariant 3** — applies are idempotent on relay message id.  A crash
#     between apply and the terminal write replays; ``questions_store`` sees its
#     own ``<!-- answer:N -->`` marker and reports ``already`` without inserting
#     a second block.  ``already`` is success with **no finalize** (epic 51 D5):
#     a re-finalize would overwrite what the first one showed the human.  A
#     crash before the first finalize therefore leaves the ✅ edit undone; the
#     relay's cleanup sweep still clears the ``#unanswered`` tag.
#   * **The answer cursor** (epic 51) — every poll sends both cursors,
#     ``after=<id watermark>&after_seq=<seq watermark or 0>``.  A v6 relay pages
#     by ``answer_seq`` (answer order) and every row carries it; an older relay
#     ignores ``after_seq``, pages by id as before, and its rows carry none, so
#     the seq watermark stays 0 and the id watermark does the work.  The mode is
#     read per page from the rows themselves.  Rollout in either order holds.
#   * **Reconcile** (epic 51 §6) — an hourly, per-entry look at the relay row
#     of every open index entry, through the same apply pipeline with
#     ``advance_watermarks=False``: it moves neither cursor.  See the module
#     docstring for its selection and its limits.
#   * **Invariant 7** — the workspace path is re-resolved **now**, at apply time,
#     from the index entry's anchor mode (:func:`resolve_target`).  The path
#     captured at ask time may be a worktree that has since been deleted.
#   * **Invariant 8** — this component spawns nothing.  No ``amux send``, no git
#     subprocess, no branch checkout, no moving or deleting of queue entries.
#     When an answer cannot be applied the only outcomes are retry and sidecar.
#   * **The 23-03 obligation** — ``QuestionsStoreError`` is caught around every
#     store call and routed to ``pending`` exactly like ``not_found``.  A queue
#     file is unreadable for ordinary reasons (a ``git checkout`` landing
#     mid-flight, a partially-synced tree, a permissions change) and one of them
#     must never take down the resident loop.
# ═══════════════════════════════════════════════════════════════════════════════


# ── Runtime paths and tunables ────────────────────────────────────────────────

#: Single-instance lock: a second copy exits rather than double-applying.
LISTEN_LOCK_PATH = Path.home() / ".claude" / "questions-listen.lock"

#: Refreshed by the loop so ``--status`` — a separate process that cannot hold
#: the lock — has something truthful to read.
STATUS_PATH = Path.home() / ".claude" / "questions-listen.status.json"

#: The relay client config; the same file epic 16's listener opts in through.
RELAY_CONFIG_PATH = Path.home() / ".config" / "claude-tg-relay" / "config.toml"

#: Where the installer records the ``questions-listen`` sub-toggle — the one
#: place the listener is switched on or off (docs/async-questions.md).
INSTALL_MANIFEST_PATH = Path.home() / ".claude" / "install-manifest.json"

#: What ``systemctl --user enable`` leaves behind; the fallback when a machine
#: has no manifest (enabled by hand, or installed before the manifest existed).
SYSTEMD_WANTS_PATH = (
    Path.home() / ".config" / "systemd" / "user" / "default.target.wants"
    / "claude-questions-listen.service"
)

#: Exit status for "cannot run: the relay config has no token / no server_url".
#: The unit carries ``RestartPreventExitStatus=78`` so a machine that is simply
#: not set up fails once and visibly instead of restarting every five seconds.
EXIT_CONFIG = 78

#: Long-poll budget per cycle (architecture §7 — matches the existing chunk).
LONG_POLL_SECONDS = 25

#: Pending-apply attempts before the sidecar fallback (architecture §7).
DEFAULT_MAX_ATTEMPTS = 10

#: The reconcile pass (epic 51 architecture §6): how often, in seconds, every
#: open index entry is checked against its relay row.  ``0`` disables it; any
#: other value is raised to :data:`MIN_RECONCILE_INTERVAL_S`, because each pass
#: costs one relay call per open entry.
DEFAULT_RECONCILE_INTERVAL_S = 3600
MIN_RECONCILE_INTERVAL_S = 60

#: Pending retry backoff: 60 s doubling to hourly.
PENDING_BACKOFF_BASE_S = 60.0
PENDING_BACKOFF_MAX_S = 3600.0

#: Network backoff: laptops sleep, so a dropped connection is the normal case.
NET_BACKOFF_BASE_S = 2.0
NET_BACKOFF_MAX_S = 300.0
NET_BACKOFF_JITTER = 0.3

#: ``401`` is fatal-with-slow-retry: the token was revoked, keep asking slowly
#: and say so in ``--status`` rather than spinning or exiting.
AUTH_RETRY_S = 300.0

#: Telegram's text limit is 4096; leave room for the provenance line.
_FINALIZE_TEXT_BUDGET = 3500

#: How often, per repository, the listener retries a git sync the tools still
#: owe (epic 46 architecture §4.5).  Only repositories whose sync-state file
#: says ``pending`` are touched, so an idle one costs a file read.
SYNC_RETRY_INTERVAL_S = 300.0

#: The listener's git budget (epic 46).  It applies answers for every
#: workspace on the machine from one single-threaded loop, and it holds each
#: repository's lock while it syncs — so it gets a much tighter allowance than
#: an interactive ``ask``: one short fetch, one short push, one re-try after a
#: lost race.  An answer is therefore written after at most
#: ``2 × LISTENER_GIT_TIMEOUT_S × (1 + LISTENER_GIT_RETRIES)`` seconds of git
#: (32 s, and only against a remote that stalls on every call); when a
#: repository's last attempt failed within the retry interval, the listener
#: does not try the network at all and writes at once.
LISTENER_GIT_TIMEOUT_S = 8.0
LISTENER_GIT_RETRIES = 1


# ── Relay client bootstrap (same shape as questions_mcp_lib) ──────────────────


def _ensure_relay_server_on_path() -> None:
    """Make ``relay_server`` importable from a checkout without installing it."""
    try:
        import importlib.util

        if importlib.util.find_spec("relay_server") is not None:
            return
    except (ImportError, ValueError):
        pass

    candidates: list[Path] = []
    env_path = os.environ.get("CLAUDE_RELAY_SERVER_PATH")
    if env_path:
        candidates.append(Path(env_path).expanduser())
    here = Path(__file__).resolve()
    candidates.extend(parent / "relay-server" for parent in here.parents)

    for cand in candidates:
        if (cand / "relay_server" / "__init__.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return


_ensure_relay_server_on_path()

try:  # pragma: no cover — exercised by the import itself
    from relay_server.client import (  # type: ignore[import-not-found]
        RelayClient,
        RelayError,
    )
except Exception:  # noqa: BLE001
    RelayClient = None  # type: ignore[assignment]

    class RelayError(Exception):  # type: ignore[no-redef]
        """Stand-in so the module imports without the relay package present."""

        def __init__(self, message: str, *, status_code: int | None = None) -> None:
            super().__init__(message)
            self.status_code = status_code


# ── Fingerprints ──────────────────────────────────────────────────────────────


def token_fingerprint(token: str) -> str:
    """A stable, non-reversible handle for an installation token.

    Written to the index and to the status file so a multi-feed listener can
    keep one watermark per installation **without ever storing token material**
    (brd §8, and the ``--status`` requirement in the task).
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


# ── Watermark accessors ───────────────────────────────────────────────────────


def feed_watermark(index: Index, fingerprint: str) -> int:
    """This feed's watermark.  ``watermarks`` is the truth; 0 means full replay.

    A fingerprint with no recorded position starts at 0 — ``after=0`` is a full
    replay of everything this installation ever had answered, which is exactly
    the recovery path for a lost index (architecture §2.4).  Replaying is safe
    because applies are idempotent (invariant 3) and an answer with no index
    entry is skipped.
    """
    return int(index.watermarks.get(fingerprint, 0))


def set_feed_watermark(
    index: Index,
    fingerprint: str,
    value: int,
    *,
    primary_fingerprint: str = "",
) -> None:
    """Advance this feed's watermark (monotonic) and mirror the primary feed.

    Monotonic on purpose: a feed page is id-ordered, but a retry or an
    out-of-order row must never move the watermark *backwards* past answers
    already accounted for.
    """
    current = int(index.watermarks.get(fingerprint, 0))
    if value > current:
        index.watermarks[fingerprint] = int(value)
    if primary_fingerprint and fingerprint == primary_fingerprint:
        index.watermark = int(index.watermarks.get(fingerprint, index.watermark))


def feed_seq_watermark(index: Index, fingerprint: str) -> int:
    """This feed's answer cursor (epic 51).  Absent means 0: a full replay."""
    return int(index.seq_watermarks.get(fingerprint, 0))


def set_feed_seq_watermark(index: Index, fingerprint: str, value: int) -> None:
    """Advance this feed's answer cursor; monotonic, like the id watermark."""
    if value > int(index.seq_watermarks.get(fingerprint, 0)):
        index.seq_watermarks[fingerprint] = int(value)


def mutate_index(
    mutator: Callable[[Index], None],
    *,
    path: Path | None = None,
    lock_path: Path | None = None,
) -> Index:
    """Read → *mutator* → write, the whole of it under the index ``flock``.

    The listener's terminal outcomes (record the pending entry / drop it, and
    advance the watermark) go through **one** call of this, so the two can never
    diverge across a crash.

    Not re-entrant: ``flock`` is taken on a fresh descriptor each time, so a
    nested call from inside *mutator* would deadlock against itself.  Mutators
    are pure index edits for that reason.
    """
    target = path if path is not None else INDEX_PATH
    lpath = lock_path if lock_path is not None else _LOCK_PATH
    with _flock_ex(lpath):
        idx = read_index(target)
        mutator(idx)
        write_index(idx, target)
    return idx


# ── Config ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ListenConfig:
    """The resolved ``[questions_listen]`` section plus the feeds to poll.

    ``tokens`` is every distinct installation token this machine holds, primary
    (the top-level ``installation_token``) first.  The answer feed is
    installation-scoped, so a role bound to its own token has its **own** feed;
    polling only the default token would silently strand every answer given to
    that role — the one outcome this component may not produce.
    """

    #: The installer's ``questions-listen`` sub-toggle (see
    #: :func:`listener_enabled`).  **Informational**: it is what ``--status``
    #: prints, and nothing in the runtime is gated on it — a listener that has
    #: been started runs.  Whether it *gets* started is systemd's business.
    enabled: bool = False
    server_url: str | None = None
    tokens: tuple[str, ...] = ()
    poll_seconds: int = LONG_POLL_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    #: Seconds between reconcile passes; ``0`` disables them (epic 51 §6).
    reconcile_interval: int = DEFAULT_RECONCILE_INTERVAL_S
    #: The machine-local ``on_applied`` hook: an argv list (never a shell
    #: string), read only from this config file.  Empty = no hook (epic 51 R7).
    on_applied: tuple[str, ...] = ()
    config_path: Path | None = None
    errors: tuple[str, ...] = ()

    @property
    def runnable(self) -> bool:
        """True when there is something to poll: a token and a server."""
        return bool(self.tokens) and bool(self.server_url)

    @property
    def primary_fingerprint(self) -> str:
        return token_fingerprint(self.tokens[0]) if self.tokens else ""

    def redacted(self) -> dict[str, Any]:
        """The resolved config as ``--status`` may print it — no token material."""
        return {
            "enabled": self.enabled,
            "server_url": self.server_url or "",
            "config_path": str(self.config_path) if self.config_path else "",
            "poll_seconds": self.poll_seconds,
            "max_attempts": self.max_attempts,
            "reconcile_interval": self.reconcile_interval,
            "on_applied": bool(self.on_applied),
            "feeds": [token_fingerprint(t) for t in self.tokens],
            "errors": list(self.errors),
        }


def listener_enabled(
    manifest_path: Path | None = None,
    wants_path: Path | None = None,
) -> bool:
    """Is the ``questions-listen`` sub-toggle on?

    The installer manifest is the setting (``./install.sh enable|disable
    questions-listen`` writes it); the systemd ``wants`` link is the fallback
    for a machine with no manifest entry.  Filesystem only — no ``systemctl``,
    so ``--status`` answers from a shell with no user bus.
    """
    manifest = manifest_path if manifest_path is not None else INSTALL_MANIFEST_PATH
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        value = data["features"]["questions"]["options"]["questions-listen"]
        if isinstance(value, bool):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    wants = wants_path if wants_path is not None else SYSTEMD_WANTS_PATH
    return os.path.lexists(wants)


def load_listen_config(
    config_path: Path | None = None,
    *,
    manifest_path: Path | None = None,
    wants_path: Path | None = None,
) -> ListenConfig:
    """Parse ``~/.config/claude-tg-relay/config.toml`` into a :class:`ListenConfig`.

    The listener needs exactly two things from this file: a ``server_url`` and at
    least one installation token.  ``[questions_listen]`` is **optional tuning**
    (``poll_seconds``, ``max_attempts``, ``reconcile_interval``).  Its
    ``enabled`` key was the pre-epic-29 opt-in and is inert: the switch is the installer's ``questions-listen``
    sub-toggle, which decides whether systemd starts the unit at all.  A key
    that is still present is reported as a config note so nobody edits it and
    wonders why nothing changed.

    A missing or unparseable file yields a config that is not
    :attr:`~ListenConfig.runnable`, with the reason in ``errors`` — it never
    raises into the loop.
    """
    path = config_path if config_path is not None else RELAY_CONFIG_PATH
    enabled = listener_enabled(manifest_path, wants_path)
    errors: list[str] = []

    if not path.is_file():
        return ListenConfig(
            enabled=enabled, config_path=path, errors=(f"{path} does not exist",)
        )

    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except Exception as exc:  # noqa: BLE001 — a bad config disables, never crashes
        return ListenConfig(
            enabled=enabled,
            config_path=path,
            errors=(f"Failed to parse {path}: {exc}",),
        )

    section = raw.get("questions_listen")
    if not isinstance(section, dict):
        section = {}

    if "enabled" in section:
        errors.append(
            "[questions_listen].enabled is inert — switch the listener with "
            "./install.sh enable|disable questions-listen"
        )

    poll_seconds = LONG_POLL_SECONDS
    raw_poll = section.get("poll_seconds", LONG_POLL_SECONDS)
    if isinstance(raw_poll, bool) or not isinstance(raw_poll, (int, float)):
        errors.append("[questions_listen].poll_seconds: expected a number, using default")
    else:
        poll_seconds = max(1, min(300, int(raw_poll)))

    max_attempts = DEFAULT_MAX_ATTEMPTS
    raw_attempts = section.get("max_attempts", DEFAULT_MAX_ATTEMPTS)
    if isinstance(raw_attempts, bool) or not isinstance(raw_attempts, (int, float)):
        errors.append("[questions_listen].max_attempts: expected a number, using default")
    else:
        max_attempts = max(1, int(raw_attempts))

    reconcile_interval = DEFAULT_RECONCILE_INTERVAL_S
    raw_reconcile = section.get("reconcile_interval", DEFAULT_RECONCILE_INTERVAL_S)
    if isinstance(raw_reconcile, bool) or not isinstance(raw_reconcile, (int, float)):
        errors.append(
            "[questions_listen].reconcile_interval: expected a number of seconds, using default"
        )
    elif raw_reconcile < 0:
        # A typo must not switch the safety net off: only 0 does that.
        errors.append(
            "[questions_listen].reconcile_interval: negative; 0 disables it, using default"
        )
    elif raw_reconcile == 0:
        reconcile_interval = 0
    else:
        reconcile_interval = max(MIN_RECONCILE_INTERVAL_S, int(raw_reconcile))

    on_applied: tuple[str, ...] = ()
    if "on_applied" in section:
        raw_hook = section["on_applied"]
        if (
            isinstance(raw_hook, list)
            and raw_hook
            and all(isinstance(a, str) and a for a in raw_hook)
        ):
            on_applied = tuple(raw_hook)
        else:
            # A string would invite shell interpolation; it is refused, not run.
            msg = (
                "[questions_listen].on_applied: expected a non-empty list of "
                "argument strings (an argv, never a shell string); hook disabled"
            )
            errors.append(msg)
            logger.warning(msg)

    # Bindings are parsed by their owning module, never re-parsed here.
    bindings = roles_config.load_bindings(path)
    errors.extend(bindings.errors)

    tokens: list[str] = []
    seen: set[str] = set()

    def _add(value: object) -> None:
        if isinstance(value, str) and value.startswith("rly_") and value not in seen:
            seen.add(value)
            tokens.append(value)

    _add(bindings.default_token)
    for _role, value in sorted(bindings.roles.items()):
        _add(value)
    for _ws, role_map in sorted(bindings.workspace_roles.items()):
        for _role, value in sorted(role_map.items()):
            _add(value)

    if not tokens:
        errors.append("no installation token in config.toml — nothing to poll")
    if not bindings.server_url:
        errors.append("server_url not configured in config.toml")

    return ListenConfig(
        enabled=enabled,
        server_url=bindings.server_url,
        tokens=tuple(tokens),
        poll_seconds=poll_seconds,
        max_attempts=max_attempts,
        reconcile_interval=reconcile_interval,
        on_applied=on_applied,
        config_path=path,
        errors=tuple(errors),
    )


# ── Workspace re-resolution (invariant 7) ─────────────────────────────────────


class ResolveError(Exception):
    """The workspace behind an index entry could not be located **now**."""


def _existing_ancestor(path: Path) -> Path | None:
    """*path* if it is a directory, else its nearest existing ancestor."""
    current = path
    while True:
        if current.is_dir():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _find_roles_toml(start: Path) -> Path | None:
    """Nearest ``.claude/roles.toml`` at or above *start*.

    Deliberately **not** ``roles_config.find_roles_file``: that honours
    ``CLAUDE_PROJECT_DIR`` (a test-isolation hook for hooks that run inside a
    session), which would make a resident daemon resolve every workspace to
    whatever directory happened to be exported into its environment.  The
    listener serves many workspaces and must key on the index entry alone.
    """
    current = start
    while True:
        candidate = current / ".claude" / "roles.toml"
        if candidate.is_file():
            return candidate
        parent = current.parent
        if parent == current:
            return None
        current = parent


def resolve_target(entry: IndexEntry) -> qs.QuestionsStore:
    """Re-resolve the queue's workspace **now**, from the entry's anchor mode.

    Invariant 7: the absolute path captured at ask time is not an address.  A
    worktree is deleted when its branch lands; a checkout is moved or re-cloned.
    So the stored ``root`` is used only as a *probe* into the filesystem — the
    root that is actually written to comes from
    :func:`questions_store.resolve_anchor` run against the workspace's current
    config, with the entry's recorded anchor mode forced back on so an entry
    written under ``anchor = "worktree"`` is not suddenly looked for in the
    primary checkout (or the reverse).

    Raises :class:`ResolveError` — routed to ``pending`` by the caller — when
    the workspace cannot be located.  It never guesses: writing an answer into
    the wrong workspace would be worse than retrying forever in plain sight.
    """
    if not entry.root:
        raise ResolveError("index entry has no root path")

    probe = _existing_ancestor(Path(entry.root).expanduser())
    if probe is None:
        raise ResolveError(f"no existing directory at or above {entry.root}")

    roles_path = _find_roles_toml(probe)
    if roles_path is None:
        raise ResolveError(f"no .claude/roles.toml at or above {probe}")

    config = qs.load_questions_config(str(probe), roles_path=roles_path)
    if config is None:
        raise ResolveError(f"{roles_path} has no [questions] section")

    if entry.anchor in ("repo", "worktree", "path"):
        config = replace(config, anchor=entry.anchor)

    anchor = qs.resolve_anchor(probe, config)

    if entry.workspace_id and anchor.workspace_id != entry.workspace_id:
        raise ResolveError(
            f"workspace_id mismatch at {anchor.root}: index says "
            f"{entry.workspace_id!r}, that checkout says {anchor.workspace_id!r}"
        )

    return qs.store_for_root(config, anchor.root)


# ── Feed state ────────────────────────────────────────────────────────────────

#: ``--status`` connection states.
FEED_STARTING = "starting"
FEED_CONNECTED = "connected"
FEED_DISCONNECTED = "disconnected"
FEED_UNAUTHORIZED = "unauthorized"


@dataclass
class Feed:
    """One installation-scoped answer feed: its token, client and poll state."""

    fingerprint: str
    token: str
    state: str = FEED_STARTING
    last_error: str = ""
    last_poll_at: str = ""
    backoff_s: float = NET_BACKOFF_BASE_S
    next_poll_at: float = 0.0
    client: Any = None
    #: How the relay paged the last non-empty page: :data:`CURSOR_SEQ` (a v6
    #: relay — rows carry ``answer_seq``) or :data:`CURSOR_ID` (an older relay).
    #: Empty until a page with rows arrives.  Diagnostic only.
    cursor: str = ""

    def public(self, watermark: int, seq_watermark: int = 0) -> dict[str, Any]:
        """The status-file view — fingerprint only, never token material."""
        return {
            "fingerprint": self.fingerprint,
            "state": self.state,
            "watermark": watermark,
            "seq_watermark": seq_watermark,
            "cursor": self.cursor,
            "last_error": self.last_error,
            "last_poll_at": self.last_poll_at,
        }


#: :attr:`Feed.cursor` values.
CURSOR_SEQ = "answer_seq"
CURSOR_ID = "id"


def _row_answer_seq(row: dict[str, Any]) -> int | None:
    """The row's ``answer_seq``, or ``None`` when absent (an older relay)."""
    value = row.get("answer_seq")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ── The listener ──────────────────────────────────────────────────────────────


def _default_client_factory(server_url: str, token: str) -> Any:
    if RelayClient is None:  # pragma: no cover — depends on the environment
        raise RelayError("relay_server package not importable")
    return RelayClient(server_url, token)


class Listener:
    """The resident loop: poll → apply → PATCH → advance the watermark.

    Constructed with explicit paths and collaborators so the whole of it is
    testable with a fake relay client, temp workspaces and no network.
    """

    def __init__(
        self,
        config: ListenConfig,
        *,
        index_path: Path | None = None,
        index_lock_path: Path | None = None,
        status_path: Path | None = None,
        client_factory: Callable[[str, str], Any] | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self.index_path = index_path if index_path is not None else INDEX_PATH
        self.index_lock_path = (
            index_lock_path if index_lock_path is not None else _LOCK_PATH
        )
        self.status_path = status_path if status_path is not None else STATUS_PATH
        self._client_factory = client_factory or _default_client_factory
        self._clock = clock or time.time
        self._sleep = sleeper or time.sleep
        self._rng = rng or random.Random()
        #: Reaper threads of the ``on_applied`` hooks this listener started.
        self._hook_threads: list[threading.Thread] = []
        self._hook_threads_lock = threading.Lock()

        self.primary_fingerprint = config.primary_fingerprint
        self.feeds: list[Feed] = [
            Feed(fingerprint=token_fingerprint(token), token=token)
            for token in config.tokens
        ]
        self.started_at = self._now_iso()
        self.last_applied: dict[str, Any] | None = None
        self.cycles = 0
        #: Repositories that still owe a git sync after the last retry pass,
        #: and when each was last looked at (epic 46 architecture §4.5).
        self.sync_pending: list[dict[str, Any]] = []
        self._sync_checked: dict[tuple[str, str], float] = {}
        self._sync_warned: dict[tuple[str, str], float] = {}
        #: The reconcile pass (epic 51 §6): when the next one is due (``None``
        #: → after the first poll) and what the last one did.
        self._next_reconcile_at: float | None = None
        self.last_reconcile: dict[str, Any] | None = None

    # ── clocks ──

    def _now(self) -> float:
        return self._clock()

    def _now_iso(self) -> str:
        return (
            datetime.fromtimestamp(self._now(), timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    # ── clients ──

    def client_for(self, feed: Feed) -> Any:
        if feed.client is None:
            feed.client = self._client_factory(self.config.server_url or "", feed.token)
        return feed.client

    def feed_by_fingerprint(self, fingerprint: str) -> Feed | None:
        for feed in self.feeds:
            if feed.fingerprint == fingerprint:
                return feed
        return None

    # ── startup migration ──

    def _seed_primary_watermark(self) -> None:
        """Seed ``watermarks[primary_fp]`` from the legacy top-level watermark.

        When 23-04 was the installed version it wrote ``index.watermark = N``
        but had no ``watermarks`` dict.  After upgrading to 23-05 the
        ``watermarks`` map is empty, so ``feed_watermark`` returns 0 and the
        primary feed replays the entire history on the first start.

        This one-time migration reads the index once and, if the primary
        fingerprint is absent from ``watermarks``, seeds it from the existing
        ``watermark`` field so the first poll starts from where 23-04 left off.

        Seeding rules — each exists for a reason:

        - Seed **only** the primary fingerprint.  A role-bound feed has
          genuinely never been polled by 23-04; starting it from 0 (a full
          replay) is safe and correct — seeding from the primary's position
          would silently skip answers that were never processed.
        - Seed **only** when the key is absent.  Never overwrite a recorded
          position; never move a watermark backwards.
        - Safe when ``watermark`` is absent (0), zero (no-op), or malformed
          (``Index.from_dict`` coerces every value to ``int``, defaulting to 0).
        """
        fp = self.primary_fingerprint
        if not fp:
            return

        def _seed(idx: Index) -> None:
            if fp in idx.watermarks:
                return  # already recorded; never overwrite
            legacy = idx.watermark  # int, 0 when absent/malformed — from_dict
            if legacy > 0:
                idx.watermarks[fp] = legacy
                # index.watermark already equals legacy, so the mirror is
                # unchanged and consistent.

        mutate_index(_seed, path=self.index_path, lock_path=self.index_lock_path)

    # ── the loop ──

    def run_forever(self, stop: Callable[[], bool] | None = None) -> None:
        """Poll until *stop* says otherwise.  Never exits on a transient error."""
        while not (stop() if stop is not None else False):
            polled = self.run_cycle()
            if polled == 0:
                # Every feed is backing off; wait for the earliest one rather
                # than spinning.  Capped so a stop() flag is noticed promptly.
                now = self._now()
                delays = [f.next_poll_at - now for f in self.feeds] or [1.0]
                self._sleep(max(0.5, min(float(self.config.poll_seconds), min(delays))))

    def run_cycle(self) -> int:
        """One pass: retry pending, poll every due feed, refresh the status file.

        Returns the number of feeds actually polled — 0 means every feed is in
        backoff and the caller should wait.
        """
        self.cycles += 1
        if self.cycles == 1:
            self._seed_primary_watermark()
        self.retry_pending()

        polled = 0
        now = self._now()
        due = [f for f in self.feeds if f.next_poll_at <= now]
        # Split the long-poll budget across the due feeds so that N feeds still
        # complete a cycle inside ``poll_seconds`` — with the ordinary single
        # feed this is exactly the architecture's ``wait=25``.
        wait = max(1, int(self.config.poll_seconds // max(1, len(due)))) if due else 0
        for feed in due:
            self.poll_feed(feed, wait)
            polled += 1

        # After the poll: the first pass runs once the feed has had its say,
        # so reconcile only ever finds what the feed did not deliver.
        self.maybe_reconcile()

        # After the poll, so a debt this very cycle created is already visible
        # in ``--status`` (its first retry waits out the interval).
        self.retry_sync_pending()
        self.write_status()
        return polled

    def poll_feed(self, feed: Feed, wait: int) -> list[dict[str, Any]]:
        """``GET /v1/answers?after=<id wm>&after_seq=<seq wm>&wait=N``, then process.

        Both cursors, always (epic 51 D3): a v6 relay honours ``after_seq`` and
        ignores ``after``; an older one ignores ``after_seq``.  Sending
        ``after_seq`` alone would make an old relay replay its first page on
        every poll.  Whether the page is in answer order is read from the rows
        (``answer_seq`` present), not assumed.
        """
        index = read_index(self.index_path)
        after = feed_watermark(index, feed.fingerprint)
        after_seq = feed_seq_watermark(index, feed.fingerprint)
        try:
            rows = self.client_for(feed).get_answers(
                after=after, after_seq=after_seq, wait=wait
            )
        except RelayError as exc:
            self._note_feed_error(feed, exc, getattr(exc, "status_code", None))
            return []
        except Exception as exc:  # noqa: BLE001 — httpx/OS errors are the normal case
            self._note_feed_error(feed, exc, None)
            return []

        feed.state = FEED_CONNECTED
        feed.last_error = ""
        feed.backoff_s = NET_BACKOFF_BASE_S
        feed.next_poll_at = self._now()
        feed.last_poll_at = self._now_iso()

        rows = [row for row in (rows or []) if isinstance(row, dict)]
        if rows:
            feed.cursor = (
                CURSOR_SEQ
                if any(_row_answer_seq(row) is not None for row in rows)
                else CURSOR_ID
            )
        for row in rows:
            self.process_answer(feed, row)
        return rows

    def _note_feed_error(self, feed: Feed, exc: BaseException, status: int | None) -> None:
        """Backoff bookkeeping.  ``401`` is fatal-with-slow-retry, not fatal."""
        feed.last_poll_at = self._now_iso()
        feed.last_error = f"{type(exc).__name__}: {exc}"
        if status == 401:
            feed.state = FEED_UNAUTHORIZED
            feed.next_poll_at = self._now() + AUTH_RETRY_S
            logger.warning(
                "answer feed %s: token rejected (401); retrying in %.0fs",
                feed.fingerprint, AUTH_RETRY_S,
            )
            return
        feed.state = FEED_DISCONNECTED
        delay = min(feed.backoff_s, NET_BACKOFF_MAX_S)
        jitter = 1.0 + self._rng.uniform(-NET_BACKOFF_JITTER, NET_BACKOFF_JITTER)
        feed.next_poll_at = self._now() + max(0.5, delay * jitter)
        feed.backoff_s = min(feed.backoff_s * 2.0, NET_BACKOFF_MAX_S)
        # Debug, not warning: a laptop that slept drops its connection every
        # time and that is not news (architecture §5.1).
        logger.debug("answer feed %s disconnected: %s", feed.fingerprint, feed.last_error)

    # ── per-answer pipeline (task §3, steps 1-6) ──

    def process_answer(
        self,
        feed: Feed,
        row: dict[str, Any],
        *,
        advance_watermarks: bool = True,
        force: bool = False,
    ) -> str:
        """Apply one answer row.  Returns the outcome for tests and logging.

        One of ``skipped`` (not ours), ``already`` (on record before this row:
        the entry has an outcome, or the queue file already cites the message —
        nothing applied, nothing finalized), ``acked``, ``applied`` or
        ``pending``.

        A row from the feed advances the watermarks in its terminal write.  A
        row built from the per-id endpoint (the reconcile pass and
        ``--apply-relay``, :meth:`answer_row`) passes
        ``advance_watermarks=False``: it is not a feed, so it moves neither
        cursor (epic 51 invariant 5); the outcome and the pending record are
        written exactly as for a feed row.  ``force`` (``--apply-relay
        --force`` only) skips step 1b, so an entry with an outcome is processed
        again; the store's idempotence (``already``) keeps that from writing a
        second answer block, and a recorded outcome is never replaced.
        """
        try:
            message_id = int(row.get("id") or 0)
        except (TypeError, ValueError):
            return "skipped"
        if message_id <= 0:
            return "skipped"

        answer_text = str(row.get("answer_text") or "")
        answered_at = str(row.get("answered_at") or "") or self._now_iso()
        answer_seq = _row_answer_seq(row)
        option_idx = _opt_int(row.get("option_idx"))
        # 57-02: an answer given on an escalated copy.  The key is absent on
        # every other row — old relay, old answer, the parent's own — so an
        # absent or falsy marker is today's behaviour exactly.
        escalated = bool(row.get("escalated"))

        # ── step 1: index lookup ──
        entry = read_index(self.index_path).messages.get(str(message_id))
        if entry is None:
            # Not ours — the feed carries every answered message of this
            # installation, permission prompts and blocking questions included —
            # or the index was lost.  Either way there is nothing to apply and
            # nothing to retry, so it is skipped and the watermark moves past it.
            # Nothing is deleted, nothing is marked applied.
            logger.debug("answer %s has no index entry; not ours", message_id)
            if advance_watermarks:
                self._advance_only(feed, message_id, answer_seq)
            return "skipped"

        # ── step 1b: an outcome is final (epic 51 invariant 4) ──
        if entry.outcome is not None and not force:
            # A replay (the after_seq=0 migration, a reset cursor) or a row the
            # reconcile pass already settled: no apply, no finalize, only the
            # watermarks move.
            logger.debug(
                "answer %s already on record (%s); skipped", message_id, entry.outcome
            )
            if advance_watermarks:
                self._advance_only(feed, message_id, answer_seq)
            return "already"

        # ── step 2: no qid → ack-notification, finalize only (brd D7) ──
        if entry.qid is None:
            self._finalize(feed, message_id, answer_text, entry)
            self._advance_only(
                feed,
                message_id,
                answer_seq,
                outcome="acked",
                advance_watermarks=advance_watermarks,
            )
            return "acked"

        # ── steps 3 + 4: re-resolve now, then apply ──
        error, late, already, written = self._apply(
            entry, message_id, answer_text, answered_at, option_idx,
            escalated=escalated,
        )

        # ── step 5: finalize the Telegram message (never for ``already``) ──
        if error is None and not already:
            self._finalize(feed, message_id, written, entry, late=late)
            self._record_applied(entry, message_id)

        # ── step 6: terminal record + outcome + watermarks, one atomic write ──
        outcome: str | None = None
        if error is None:
            outcome = "late" if late else "applied"
        self._terminal(
            feed,
            message_id=message_id,
            answer_seq=answer_seq,
            error=error,
            outcome=outcome,
            answer=answer_text,
            answered_at=answered_at,
            option_idx=option_idx,
            escalated=escalated,
            advance_watermarks=advance_watermarks,
        )
        if error is not None:
            return "pending"
        if not already:
            # After the terminal locked write, outside every lock.
            self._run_on_applied(entry, message_id)
        return "already" if already else "applied"

    def _run_on_applied(self, entry: IndexEntry, message_id: int) -> None:
        """Fire the operator's ``on_applied`` argv hook; never raises, never waits.

        The argv comes only from the listener's own machine-local config
        (:attr:`ListenConfig.on_applied`) and is run without a shell.  The
        qid, queue-file path, relay id and workspace id travel as environment
        variables, never in argv.  The child gets its own session; a daemon
        thread reaps it, and kills its whole process group once
        :data:`ON_APPLIED_TIMEOUT_S` passes, so a hung hook costs the loop
        nothing.  Its exit status is only logged (epic 51 R7; amends epic 23
        invariant 8).
        """
        argv = self.config.on_applied
        if not argv:
            return
        env = dict(os.environ)
        env.update(
            QUESTIONS_QID=entry.qid or "",
            QUESTIONS_REL_PATH=entry.rel_path or "",
            QUESTIONS_RELAY_ID=str(message_id),
            QUESTIONS_WORKSPACE_ID=entry.workspace_id or "",
        )
        try:
            proc = subprocess.Popen(
                list(argv),
                shell=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001 — a hook never fails an apply
            logger.warning("on_applied hook for relay #%s not started: %s", message_id, exc)
            return
        try:
            thread = threading.Thread(
                target=self._reap_hook,
                args=(proc, message_id),
                name=f"on-applied-{message_id}",
                daemon=True,
            )
            thread.start()
            with self._hook_threads_lock:
                self._hook_threads = [t for t in self._hook_threads if t.is_alive()]
                self._hook_threads.append(thread)
        except Exception as exc:  # noqa: BLE001
            logger.warning("on_applied hook for relay #%s not reaped: %s", message_id, exc)

    def wait_for_hooks(self, timeout: float | None = None) -> bool:
        """Block until every hook this listener started has been reaped.

        A short-lived owner (``claude-questions --apply-relay``) calls this
        before it exits: the reaper threads are daemons, so without the wait
        a hung hook would outlive the process with no bound.  The reapers
        kill an over-running hook's process group at
        :data:`ON_APPLIED_TIMEOUT_S`; the default wait is that bound plus a
        small margin.  Returns ``True`` when nothing is left running.  The
        long-lived listener loop never calls this.
        """
        if timeout is None:
            timeout = ON_APPLIED_TIMEOUT_S + 2
        deadline = time.monotonic() + timeout
        with self._hook_threads_lock:
            threads = list(self._hook_threads)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in threads)

    @staticmethod
    def _reap_hook(proc: "subprocess.Popen[bytes]", message_id: int) -> None:
        try:
            try:
                code = proc.wait(timeout=ON_APPLIED_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.kill()
                proc.wait()
                logger.warning(
                    "on_applied hook for relay #%s killed after %ss",
                    message_id, ON_APPLIED_TIMEOUT_S,
                )
                return
            if code != 0:
                logger.warning("on_applied hook for relay #%s exited %s", message_id, code)
            else:
                logger.info("on_applied hook for relay #%s exited 0", message_id)
        except Exception:  # noqa: BLE001
            logger.exception("on_applied hook reaper for relay #%s failed", message_id)

    def _apply(
        self,
        entry: IndexEntry,
        message_id: int,
        answer_text: str,
        answered_at: str,
        option_idx: int | None = None,
        *,
        escalated: bool = False,
    ) -> tuple[str | None, bool, bool, str]:
        """Steps 3 + 4.  Returns ``(error, late, already, written)``.

        ``written`` is the text the store recorded: *answer_text*, or the full
        option when *option_idx* named a button whose option the store could
        prove (epic 51 D8).  The finalize text uses it, so the Telegram message
        and the queue file agree; it is *answer_text* on every failure.

        ``error`` is ``None`` on success, else the failure reason.  ``late`` is
        True when the answer was recorded under an entry that was no longer
        open — withdrawn, or resolved by hand — and so did not change its
        status (epic 46 D5).  A late answer is a success: it is on record.
        ``already`` is True when the store found an answer block already citing
        this message id and wrote nothing (``ApplyResult.ALREADY``, epic 51
        D5): a success whose caller must **not** finalize, and whose recorded
        outcome is ``applied``.

        Every store call is wrapped: ``QuestionsStoreError`` (a corrupt or
        unreadable queue file — the 23-03 obligation), ``not_found`` and
        ``conflict`` all become a reason string and route to ``pending``.  None
        of them may escape into the loop, and none of them is ever treated as an
        apply.

        The write goes through ``questions_git.run``, so in a workspace with
        ``[questions] sync`` on, **the listener commits and pushes what it
        writes** (epic 46 D12) — an answer that arrives with no session running
        does not sit uncommitted in the primary checkout.  ``run`` never raises
        for a git reason: whatever git could not do is recorded in the
        repository's sync state and retried by :meth:`retry_sync_pending`.

        Git gets a short, fixed budget here (:data:`LISTENER_GIT_TIMEOUT_S`),
        and none at all while a repository's last attempt is known to have
        failed: the answer is the point, the commit can follow.
        """
        qid = entry.qid or ""
        try:
            store = resolve_target(entry)
        except ResolveError as exc:
            return f"workspace not resolvable: {exc}", False, False, answer_text
        except qs.QuestionsStoreError as exc:
            return f"store error while resolving: {exc}", False, False, answer_text
        except OSError as exc:
            return f"io error while resolving: {exc}", False, False, answer_text
        except Exception as exc:  # noqa: BLE001 — see below
            logger.exception("unexpected error resolving message %s", message_id)
            return f"unexpected error while resolving: {type(exc).__name__}: {exc}", False, False, answer_text

        written = [answer_text]

        def _write(s: qs.QuestionsStore) -> qs.ApplyResult:
            # One lock across resolve and apply (re-entrant; qg.run already holds
            # it when sync is on), so both read the same file either way.
            with s.lock():
                # What the finalize will show, read the same way the apply will
                # resolve it; the queue file is parsed only inside the store.
                written[0] = s.resolve_answer_text(
                    qid,
                    answer_text,
                    option_idx,
                    rel_path=entry.rel_path or None,
                    role=entry.role,
                )
                return s.apply_answer(
                    qid,
                    answer_text,
                    self._answered_by(entry, escalated=escalated, store=store),
                    message_id,
                    rel_path=entry.rel_path or None,
                    role=entry.role,
                    answered_at=answered_at,
                    option_idx=option_idx,
                )

        try:
            result, report = qg.run(
                store,
                _write,
                summary=f"answer {qid} (relay #{message_id})",
                network_timeout=LISTENER_GIT_TIMEOUT_S,
                retries=LISTENER_GIT_RETRIES,
                # A repository that failed to sync within the last interval is
                # not asked again now: a batch of answers during an outage must
                # cost one timeout, not one each.
                offline=self._sync_failed_recently((entry.workspace_id, entry.root)),
            )
        except qs.QuestionsStoreError as exc:
            return f"store error: {exc}", False, False, answer_text
        except OSError as exc:
            return f"io error: {exc}", False, False, answer_text
        except Exception as exc:  # noqa: BLE001
            # The catch-all is deliberate and loud.  This is the component whose
            # whole job is to never lose a human decision: an unforeseen error
            # from one workspace's file must become a retryable ``pending``
            # entry, not the death of the resident loop.  ``logger.exception``
            # keeps the traceback in the journal, so it is surfaced, not masked.
            logger.exception("unexpected error applying message %s", message_id)
            return f"unexpected error: {type(exc).__name__}: {exc}", False, False, answer_text

        if report is not None and report.pending:
            # The answer *is* in the file; only the commit or the push is owed.
            # Whatever blocked git a moment ago is still there, so the retry
            # pass waits out a full interval before trying again.
            self._sync_checked[(entry.workspace_id, entry.root)] = self._now()
            logger.warning(
                "answer %s applied to %s but not fully synced (%s); will retry",
                message_id, qid, report.reason,
            )
        elif report is not None:
            self._sync_checked.pop((entry.workspace_id, entry.root), None)

        if result is qs.ApplyResult.APPLIED:
            return None, False, False, written[0]
        if result is qs.ApplyResult.ALREADY:
            logger.info(
                "answer %s already on record under %s; nothing written, not re-finalized",
                message_id, qid,
            )
            return None, False, True, written[0]
        if result is qs.ApplyResult.LATE:
            logger.info(
                "answer %s recorded under %s as a late answer; the entry was no longer open",
                message_id, qid,
            )
            return None, True, False, written[0]
        if result is qs.ApplyResult.CONFLICT:
            # Two entries claim this id in the target file.  The store refuses
            # to guess and so does this: retryable, kept in ``pending``, visible
            # in ``pending_answers``.  Never silently applied to a guess.
            return f"conflict: more than one entry for {qid} in {entry.rel_path or '(queue set)'}", False, False, answer_text
        return f"not_found: no entry for {qid} in {entry.rel_path or '(queue set)'}", False, False, answer_text

    @staticmethod
    def _answered_by(
        entry: IndexEntry,
        *,
        escalated: bool = False,
        store: qs.QuestionsStore | None = None,
    ) -> str:
        """The provenance field: the index entry's role rendered as its alias.

        An answer recorded on an **escalated copy** — the feed's ``escalated``
        marker (57-02) — keeps the asked-of role and names the decider, the
        way the blocking path does (15-05 §3): ``@ux (answered by Operator)``,
        with the default role's title from the workspace's roles.toml.  An
        unmarked event renders exactly as before.
        """
        base = f"@{entry.role}" if entry.role else "telegram"
        if not escalated:
            return base
        return f"{base} (answered by {Listener._default_role_title(store)})"

    @staticmethod
    def _default_role_title(store: qs.QuestionsStore | None) -> str:
        """The default role's title, resolved the way 15-05 resolves it.

        The blocking path's authority is ``resolve_destination(catalog,
        bindings, None)``'s title; the title alone is read off the same
        catalog — the workspace's roles.toml via :mod:`roles_config`, the one
        parser every hook shares.  ``store`` is ``None`` only when a caller
        had nothing to resolve against, and the resolution itself never
        raises: no roles config, an unparseable one, or a catalog with no
        default role degrades to the literal ``Operator``.  ``roles_path`` is
        required so the resolution keys on the workspace alone —
        ``load_catalog`` with no path would honour ``CLAUDE_PROJECT_DIR``,
        which the listener deliberately never does (:func:`_find_roles_toml`).
        """
        if store is not None and store.config.roles_path:
            catalog = roles_config.load_catalog(
                str(store.root), path=store.config.roles_path
            )
            if catalog is not None:
                role = catalog.roles.get(catalog.default_role)
                if role is not None and role.title:
                    return role.title
        return "Operator"

    def _finalize(
        self,
        feed: Feed | None,
        message_id: int,
        answer_text: str,
        entry: IndexEntry | None,
        late: bool = False,
    ) -> bool:
        """Step 5 — ``PATCH /v1/messages/{id}`` to ``✅ <answer>``.

        The finalization the blocking hook would have done: it strips the
        keyboard and clears the ``#unanswered`` tag.  Best-effort by design —
        the decision is already durable in the queue file, and epic 19's cleanup
        sweep covers the tag if this never lands.  A *crash* here replays (the
        watermark has not moved); a *failure* here is logged and the watermark
        still advances, because a message that cannot be edited must not stall
        every later answer.
        """
        if feed is None:
            logger.info(
                "message %s applied but not finalized: its installation is no "
                "longer configured on this machine",
                message_id,
            )
            return False
        text = self._finalize_text(answer_text, entry, late=late)
        try:
            self.client_for(feed).edit_message(message_id, text=text)
            return True
        except RelayError as exc:
            logger.warning("finalize PATCH failed for message %s: %s", message_id, exc)
        except Exception as exc:  # noqa: BLE001 — transport errors are normal
            logger.warning("finalize PATCH failed for message %s: %s", message_id, exc)
        return False

    @staticmethod
    def _finalize_text(
        answer_text: str,
        entry: IndexEntry | None,
        late: bool = False,
    ) -> str:
        """``✅ <answer>`` plus a provenance line, HTML-escaped for Telegram.

        A *late* answer says so: the human should know the question had been
        withdrawn (or otherwise closed) and that their reply was kept on record
        without reopening it.
        """
        body = answer_text.strip()
        if len(body) > _FINALIZE_TEXT_BUDGET:
            body = body[:_FINALIZE_TEXT_BUDGET] + "…"
        escaped = html.escape(body, quote=False) or "(answered)"
        line = f"✅ {escaped}"
        if late:
            line += (
                "\n\n<i>Recorded as a late answer — this question was no longer "
                "open (withdrawn or already closed), so its status was not changed.</i>"
            )
        if entry is None:
            return line
        parts = [p for p in (entry.qid or "", entry.workspace_id or "") if p]
        if not parts:
            return line
        return line + "\n\n<i>" + html.escape(" · ".join(parts), quote=False) + "</i>"

    def _record_applied(self, entry: IndexEntry, message_id: int) -> None:
        self.last_applied = {
            "message_id": message_id,
            "qid": entry.qid,
            "workspace_id": entry.workspace_id,
            "rel_path": entry.rel_path,
            "applied_at": self._now_iso(),
        }

    # ── index writes ──

    def _advance_watermarks(
        self, idx: Index, feed: Feed, message_id: int, answer_seq: int | None
    ) -> None:
        """Both cursors, inside a caller's locked write (epic 51 invariant 5).

        The id watermark always moves (to ``max(current, id)``), so a relay
        rollback degrades to today's behaviour rather than to a full replay;
        the seq watermark moves only for a row that carries ``answer_seq``.
        """
        set_feed_watermark(
            idx,
            feed.fingerprint,
            message_id,
            primary_fingerprint=self.primary_fingerprint,
        )
        if answer_seq is not None:
            set_feed_seq_watermark(idx, feed.fingerprint, answer_seq)

    @staticmethod
    def _mark_entry(
        idx: Index,
        message_id: int,
        *,
        outcome: str | None,
        closed_at: str,
        token_fp: str,
    ) -> None:
        """Record an outcome and/or the carrying feed on the entry, in place.

        Never overwrites: an outcome once written is final (epic 51 invariant
        4), and a ``token_fp`` already recorded — by the MCP at creation — is the
        authority.  A no-op when the entry is gone.
        """
        entry = idx.messages.get(str(message_id))
        if entry is None:
            return
        if outcome is not None and entry.outcome is None:
            entry.outcome = outcome
            entry.closed_at = closed_at
        if token_fp and entry.token_fp is None:
            entry.token_fp = token_fp

    def _advance_only(
        self,
        feed: Feed,
        message_id: int,
        answer_seq: int | None = None,
        *,
        outcome: str | None = None,
        advance_watermarks: bool = True,
    ) -> None:
        """Advance the watermarks for an answer with no apply attached to it.

        With *outcome* (an ack: ``acked``) the entry records it, and the feed
        that carried it, in the same write.  Without one (not ours, or already
        on record) nothing but the watermarks changes.  With
        ``advance_watermarks=False`` (a row that is not from the feed) only the
        outcome is written.
        """
        now_iso = self._now_iso()

        def _mutate(idx: Index) -> None:
            if outcome is not None:
                self._mark_entry(
                    idx,
                    message_id,
                    outcome=outcome,
                    closed_at=now_iso,
                    token_fp=feed.fingerprint,
                )
            if advance_watermarks:
                self._advance_watermarks(idx, feed, message_id, answer_seq)

        mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock_path)

    def _terminal(
        self,
        feed: Feed,
        *,
        message_id: int,
        error: str | None,
        answer: str,
        answered_at: str,
        answer_seq: int | None = None,
        outcome: str | None = None,
        option_idx: int | None = None,
        escalated: bool = False,
        advance_watermarks: bool = True,
    ) -> None:
        """Record the terminal outcome **and** advance the watermarks, atomically.

        Invariant 2 lives here.  Because the ``pending`` upsert (or removal),
        the entry's ``outcome`` (on success: ``applied`` or ``late``) and the
        advance of both watermarks are one ``flock``-ed read-modify-write, no
        crash can produce a watermark that has moved past an answer nothing is
        tracking, an outcome without its advance, nor a pending entry that a
        later replay would duplicate.  A failure records no outcome.  Either
        way the entry learns the feed that carried it, if it did not know.
        ``advance_watermarks=False`` (a row not from the feed: reconcile,
        ``--apply-relay``) writes the same record and moves no cursor.
        """
        now_iso = self._now_iso()
        fingerprint = feed.fingerprint

        def _mutate(idx: Index) -> None:
            existing = next(
                (p for p in idx.pending if p.message_id == message_id), None
            )
            if error is None:
                if existing is not None:
                    idx.pending.remove(existing)
            elif existing is not None:
                existing.attempts += 1
                existing.last_error = error
                existing.last_attempt_at = now_iso
                existing.answer = answer
                existing.answered_at = answered_at or existing.answered_at
                existing.option_idx = option_idx
                existing.escalated = escalated
                existing.token_fp = fingerprint
            else:
                idx.pending.append(
                    PendingApply(
                        message_id=message_id,
                        answer=answer,
                        attempts=1,
                        first_failed_at=now_iso,
                        last_error=error,
                        answered_at=answered_at,
                        last_attempt_at=now_iso,
                        token_fp=fingerprint,
                        option_idx=option_idx,
                        escalated=escalated,
                    )
                )
            self._mark_entry(
                idx,
                message_id,
                outcome=outcome if error is None else None,
                closed_at=now_iso,
                token_fp=fingerprint,
            )
            if advance_watermarks:
                self._advance_watermarks(idx, feed, message_id, answer_seq)

        mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock_path)
        if error is not None:
            logger.warning(
                "answer %s could not be applied (%s); kept in pending", message_id, error
            )

    # ── pending retries and the sidecar (task §4) ──

    def pending_due(self, pending: PendingApply, now: float) -> bool:
        """True when *pending* has waited out its backoff.

        60 s doubling to roughly hourly (architecture §7).  A missing
        ``last_attempt_at`` — an entry written by an older build, or one whose
        timestamp is unparseable — is treated as due, because retrying early is
        harmless and never retrying is not.
        """
        if pending.attempts <= 0 or not pending.last_attempt_at:
            return True
        last = _parse_iso(pending.last_attempt_at)
        if last is None:
            return True
        delay = min(
            PENDING_BACKOFF_BASE_S * (2 ** (pending.attempts - 1)),
            PENDING_BACKOFF_MAX_S,
        )
        return now >= last + delay

    def retry_pending(self) -> int:
        """Re-attempt every due ``pending`` entry.  Returns how many were applied.

        A success drops the entry from ``pending`` and records its outcome in
        the same write.  An answer the store finds already on record
        (``already``) is dropped and recorded as ``applied`` too, but is not
        finalized and not counted: it was not applied now.
        """
        index = read_index(self.index_path)
        if not index.pending:
            return 0

        applied = 0
        now = self._now()
        for pending in list(index.pending):
            if not self.pending_due(pending, now):
                continue
            entry = index.messages.get(str(pending.message_id))
            feed = self.feed_by_fingerprint(pending.token_fp)

            if entry is None or entry.qid is None:
                # No routing record (or an ack that should never have pended):
                # nothing to apply and nothing the sidecar could be written
                # against.  Kept, counted and surfaced rather than dropped.
                self._bump_pending(
                    pending.message_id, "no routable index entry for this message"
                )
                continue

            error, late, already, written = self._apply(
                entry,
                pending.message_id,
                pending.answer,
                pending.answered_at or self._now_iso(),
                pending.option_idx,
                escalated=pending.escalated,
            )
            if error is None:
                if not already:
                    self._finalize(feed, pending.message_id, written, entry, late=late)
                    self._record_applied(entry, pending.message_id)
                    applied += 1
                self._drop_pending(
                    pending.message_id, outcome="late" if late else "applied"
                )
                if not already:
                    self._run_on_applied(entry, pending.message_id)
                continue

            attempts = pending.attempts + 1
            if attempts >= self.config.max_attempts:
                ok, side_error = self._sidecar(entry, pending)
                if ok:
                    self._drop_pending(pending.message_id)
                    continue
                error = f"{error}; sidecar failed: {side_error}"
            self._bump_pending(pending.message_id, error)
        return applied

    def _sync_failed_recently(self, key: tuple[str, str]) -> bool:
        last = self._sync_checked.get(key)
        return last is not None and self._now() - last < SYNC_RETRY_INTERVAL_S

    def retry_sync_pending(self) -> int:
        """Pay the git debts the tools left behind.  Returns how many syncs ran.

        A degraded transaction — no network at ``ask`` time, a rebase in
        progress when an answer landed — writes the file and marks its
        repository *pending*.  This pass retries those, and only those: a
        repository whose sync-state file does not say ``pending`` is never
        touched.  (That bounds *when* the listener syncs, not *what* a sync
        carries: paying a debt publishes every queue file that differs from the
        upstream, a hand edit sitting in one included.)

        At most once per :data:`SYNC_RETRY_INTERVAL_S` per repository, and no
        failure escapes: ``questions_git`` reports, and anything else is logged.
        """
        now = self._now()
        targets: dict[tuple[str, str], IndexEntry] = {}
        for entry in read_index(self.index_path).messages.values():
            if entry.qid:
                targets.setdefault((entry.workspace_id, entry.root), entry)

        ran = 0
        owed: list[dict[str, Any]] = []
        for key, entry in targets.items():
            try:
                store = resolve_target(entry)
                if store.config.sync not in ("commit", "push") or not qg.is_pending(store):
                    continue
                last = self._sync_checked.get(key)
                if last is not None and now - last < SYNC_RETRY_INTERVAL_S:
                    # Owed, but not due: report it, do not retry it yet.
                    owed.append({
                        "key": list(key),
                        "workspace_id": entry.workspace_id,
                        "root": str(store.root),
                        "reason": str(qg.read_state(store).get("pending_reason") or ""),
                    })
                    continue
                self._sync_checked[key] = now
                report = qg.sync(
                    store,
                    network_timeout=LISTENER_GIT_TIMEOUT_S,
                    retries=LISTENER_GIT_RETRIES,
                )
                ran += 1
            except Exception as exc:  # noqa: BLE001 — never into the loop
                # Once per interval, not once per cycle: a workspace that
                # cannot even be resolved (moved, deleted) fails here on every
                # pass, before the throttle above is reached.
                warned = self._sync_warned.get(key)
                if warned is None or now - warned >= SYNC_RETRY_INTERVAL_S:
                    logger.warning("sync retry for %s failed: %s", entry.workspace_id, exc)
                    self._sync_warned[key] = now
                continue
            if report is not None and report.pending:
                owed.append({
                    "key": list(key),
                    "workspace_id": entry.workspace_id,
                    "root": str(store.root),
                    "reason": report.reason,
                })
                logger.info("sync still pending for %s: %s", entry.workspace_id, report.reason)
            elif report is not None:
                # Paid.  Forget the failure, or the next answer would be
                # written "offline" for no reason.
                self._sync_checked.pop(key, None)
                logger.info(
                    "sync retry for %s done (committed=%s pushed=%s)",
                    entry.workspace_id, report.committed, report.pushed,
                )
        self.sync_pending = owed
        return ran

    def _bump_pending(self, message_id: int, error: str) -> None:
        now_iso = self._now_iso()

        def _mutate(idx: Index) -> None:
            for p in idx.pending:
                if p.message_id == message_id:
                    p.attempts += 1
                    p.last_error = error
                    p.last_attempt_at = now_iso
                    return

        mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock_path)

    def _drop_pending(self, message_id: int, *, outcome: str | None = None) -> None:
        """Drop *message_id* from ``pending``; with *outcome*, record it too.

        One write, so a retry that succeeded can never be dropped without its
        outcome (or recorded without being dropped).  The sidecar drop passes
        no outcome: the answer was not applied to its entry.
        """
        now_iso = self._now_iso()

        def _mutate(idx: Index) -> None:
            idx.pending = [p for p in idx.pending if p.message_id != message_id]
            if outcome is not None:
                self._mark_entry(
                    idx, message_id, outcome=outcome, closed_at=now_iso, token_fp=""
                )

        mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock_path)

    def _sidecar(self, entry: IndexEntry, pending: PendingApply) -> tuple[bool, str]:
        """Write the answer to ``<dir>/answered/<qid>.md`` (brd D10, §6.3).

        The last resort, after ``max_attempts``: the original entry could not be
        located, so the answer is written beside the queue with a note saying so.
        Visible and reviewable in git, never silently lost.

        It is **not** a queue file — ``answered/`` is scanned for id allocation
        only — but the answer text still goes through the store's escaper
        (invariant 11), and the write takes the store's own directory lock.
        Idempotent: a sidecar already citing this relay message id is success.
        """
        qid = entry.qid or f"msg-{pending.message_id}"
        try:
            store = resolve_target(entry)
        except (ResolveError, qs.QuestionsStoreError, OSError) as exc:
            return False, str(exc)

        try:
            block = qs.render_answer_block(
                store.fmt,
                qid=qid,
                answer_text=pending.answer,
                answered_by=self._answered_by(
                    entry, escalated=pending.escalated, store=store
                ),
                message_id=pending.message_id,
                answered_at=pending.answered_at or self._now_iso(),
            )
        except qs.QuestionsStoreError as exc:
            return False, f"answer block not renderable: {exc}"

        note = (
            f"> The original entry for {qid} could not be located after "
            f"{pending.attempts} attempts. Last error: {pending.last_error or 'unknown'}. "
            f"Recorded here so the answer is not lost (brd D10)."
        )
        header = f"# {qid} — answer recorded without its entry"

        path = _sidecar_path(store, qid)
        try:
            with store.lock():
                # Read and written through the store: under its lock, and never
                # over an edit made to the file in between (task 50).
                existing = store.read_text(path) or ""
                if existing and _cites_message(existing, pending.message_id):
                    return True, ""
                parts: list[str] = []
                if existing:
                    parts.append(existing.rstrip("\n"))
                else:
                    parts.append(header)
                parts.append("")
                parts.append(note)
                parts.append("")
                parts.extend(block)
                store.write_text(path, "\n".join(parts) + "\n")
        except qs.QuestionsStoreError as exc:
            return False, str(exc)
        except OSError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 — a failed sidecar keeps it pending
            logger.exception("unexpected error writing the sidecar for %s", qid)
            return False, f"{type(exc).__name__}: {exc}"

        logger.warning(
            "answer for %s written to the sidecar %s after %s attempts",
            qid, path, pending.attempts,
        )
        return True, ""

    def _sidecar_on_record(self, entry: IndexEntry, message_id: int) -> bool:
        """True when this answer already sits in the entry's sidecar.

        Such an answer ended in ``answered/<qid>.md`` after ``max_attempts``
        and was dropped from ``pending`` with no outcome (the outcome
        vocabulary has none for it), so the index alone cannot tell it from an
        answer never seen.  The sidecar itself can.  Any doubt (the workspace
        does not resolve, the file cannot be read) is False.
        """
        if not entry.qid:
            return False
        try:
            path = _sidecar_path(resolve_target(entry), entry.qid)
            if not path.is_file():
                return False
            return _cites_message(path.read_text(encoding="utf-8", errors="replace"), message_id)
        except Exception:  # noqa: BLE001 — unknown is "not on record"
            return False

    # ── the reconcile pass and --apply-relay (epic 51 architecture §6, §7) ──

    def maybe_reconcile(self) -> bool:
        """Run :meth:`reconcile` when it is due.  Returns True when it ran.

        Due after the first poll, then once per
        :attr:`ListenConfig.reconcile_interval` seconds; never when that is
        ``0``.  The next pass is scheduled before this one runs, so a pass that
        fails is not retried at once.  Nothing escapes into the loop.
        """
        interval = self.config.reconcile_interval
        if interval <= 0:
            return False
        now = self._now()
        if self._next_reconcile_at is not None and now < self._next_reconcile_at:
            return False
        self._next_reconcile_at = now + interval
        try:
            self.reconcile()
        except Exception:  # noqa: BLE001 — the safety net must not sink the loop
            logger.exception("reconcile pass failed; the next one is in %ss", interval)
        return True

    def reconcile(self) -> dict[str, Any]:
        """One reconcile pass over the index.  Returns (and keeps) its counts.

        For every entry with a ``qid``, no ``outcome``, no ``pending`` record
        and no sidecar citing it: one ``wait=0`` look at its relay row
        (:meth:`settle_from_relay`).  ``probed`` counts the entries asked
        about; ``applied`` the answers written; ``recorded`` the outcomes
        written without an apply (``cancelled``, ``expired``, and an answer
        the queue file already held); ``missing`` the entries no feed knows.
        No watermark moves.
        """
        counts = {"probed": 0, "applied": 0, "recorded": 0, "missing": 0}
        started = self._now_iso()
        index = read_index(self.index_path)
        pending_ids = {p.message_id for p in index.pending}
        #: Feeds whose relay could not be reached during this pass: not asked
        #: again until the next one, so an outage costs one timeout per feed.
        down: set[str] = set()

        for key, entry in sorted(index.messages.items(), key=lambda kv: _int_or_zero(kv[0])):
            message_id = _int_or_zero(key)
            if message_id <= 0 or not entry.qid or entry.outcome is not None:
                continue
            if message_id in pending_ids:
                continue  # the retry pass owns it
            if self._sidecar_on_record(entry, message_id):
                continue
            try:
                result = self.settle_from_relay(message_id, entry, down=down)
            except Exception:  # noqa: BLE001 — one entry never stops the pass
                logger.exception("reconcile: relay #%s failed", message_id)
                continue
            if result["probed"]:
                counts["probed"] += 1
            outcome = result["result"]
            if outcome == "applied":
                counts["applied"] += 1
            elif outcome in ("already", "cancelled", "expired"):
                counts["recorded"] += 1
            elif outcome == "missing":
                counts["missing"] += 1

        self.last_reconcile = {"at": started, **counts}
        if counts["applied"] or counts["recorded"] or counts["missing"]:
            logger.info(
                "reconcile: probed=%d applied=%d recorded=%d missing=%d",
                counts["probed"], counts["applied"], counts["recorded"], counts["missing"],
            )
        return self.last_reconcile

    def settle_from_relay(
        self,
        message_id: int,
        entry: IndexEntry,
        *,
        force: bool = False,
        down: set[str] | None = None,
    ) -> dict[str, Any]:
        """Architecture §6 steps 1-3 for one index entry.  Never moves a watermark.

        1. The feed: the one whose fingerprint is ``token_fp``; for an entry
           with none, each feed in turn (the endpoint is installation-scoped,
           so a 404 means "another installation's message").  Every feed 404ing
           records ``missing``.
        2. One ``GET /v1/messages/{id}/answer?wait=0``.
        3. ``answered`` → :meth:`answer_row` → :meth:`process_answer`;
           ``cancelled`` / ``expired`` → the outcome is recorded, with no queue
           write and no Telegram edit (the relay rendered those itself);
           ``open`` → nothing.  The feed learned by probing is recorded as
           ``token_fp`` in the same write (for ``answered``, in
           :meth:`_terminal`'s).

        Returns ``{"result", "probed", "state", "feed", "error"}``.  ``result``
        is what :meth:`process_answer` returned, or ``cancelled``, ``expired``,
        ``open``, ``unknown`` (a state this build does not know), ``missing``,
        or ``unreachable`` (no configured feed, or the relay could not be
        asked: try again later).  *force* is passed to :meth:`process_answer`
        (``--apply-relay --force``).  *down* collects the feeds whose relay was
        unreachable, and skips them.
        """
        down = down if down is not None else set()
        out: dict[str, Any] = {
            "result": "unreachable", "probed": False, "state": "", "feed": "", "error": "",
        }

        if entry.token_fp:
            feed = self.feed_by_fingerprint(entry.token_fp)
            if feed is None:
                out["error"] = (
                    f"its installation ({entry.token_fp}) is not configured on this machine"
                )
                return out
            candidates = [feed]
        else:
            candidates = list(self.feeds)
        if not candidates:
            out["error"] = "no installation token configured"
            return out

        response: dict[str, Any] | None = None
        found: Feed | None = None
        not_found = 0
        errors: list[str] = []
        for feed in candidates:
            if feed.fingerprint in down:
                errors.append(f"{feed.fingerprint}: relay unreachable this pass")
                continue
            out["probed"] = True
            try:
                reply = self.client_for(feed).get_answer(message_id)
            except Exception as exc:  # noqa: BLE001 — RelayError, transport, anything
                status = getattr(exc, "status_code", None)
                if status == 404:
                    not_found += 1
                    continue
                errors.append(f"{feed.fingerprint}: {type(exc).__name__}: {exc}")
                if status is None:
                    down.add(feed.fingerprint)
                continue
            response = reply if isinstance(reply, dict) else {}
            found = feed
            break

        if found is None or response is None:
            if not_found == len(candidates):
                self._record_relay_outcome(message_id, "missing", token_fp="")
                logger.warning(
                    "relay #%s (%s): no configured installation knows this message; "
                    "recorded as missing",
                    message_id, entry.qid or "ack",
                )
                out["result"] = "missing"
                return out
            out["error"] = "; ".join(errors)
            logger.debug("relay #%s not settled: %s", message_id, out["error"])
            return out

        state = str(response.get("state") or "")
        out["state"] = state
        out["feed"] = found.fingerprint
        learned = found.fingerprint if entry.token_fp is None else ""

        if state == "answered":
            out["result"] = self.process_answer(
                found,
                self.answer_row(message_id, response),
                advance_watermarks=False,
                force=force,
            )
        elif state in ("cancelled", "expired"):
            self._record_relay_outcome(message_id, state, token_fp=found.fingerprint)
            out["result"] = state
        else:
            if learned:
                self._record_relay_outcome(message_id, None, token_fp=learned)
            out["result"] = "open" if state == "open" else "unknown"
        return out

    def answer_row(self, message_id: int, response: dict[str, Any]) -> dict[str, Any]:
        """A feed-shaped row from a per-id ``AnswerResponse`` (§6 and §7 share it).

        ``answer_text`` follows the relay's ``_format_answer_rows`` rule: the
        button ``label``, else the reply ``text``.  ``answered_at`` falls back
        to now for an older relay, which does not send it, as
        :meth:`process_answer` does for a feed row without one.
        ``answer_seq`` is carried when present; a reconcile row never moves
        the cursor with it.  The ``escalated`` copy marker (57-02) is carried
        the same way the feed shapes it — a top-level key, absent when
        unmarked.
        """
        answer = response.get("answer")
        if not isinstance(answer, dict):
            answer = {}
        row: dict[str, Any] = {
            "id": message_id,
            "answer_text": str(answer.get("label") or answer.get("text") or ""),
            "via": str(answer.get("via") or ""),
            "option_idx": answer.get("option_idx"),
            "answered_at": str(response.get("answered_at") or "") or self._now_iso(),
        }
        if answer.get("escalated"):
            # 57-02: the raw ``answer_json`` carries the copy marker; the feed
            # shapes it as a top-level key, so the reconcile row does too.
            row["escalated"] = True
        answer_seq = _row_answer_seq(response)
        if answer_seq is not None:
            row["answer_seq"] = answer_seq
        return row

    def _record_relay_outcome(
        self, message_id: int, outcome: str | None, *, token_fp: str
    ) -> None:
        """Record what the relay said about an entry (and/or its feed); one write.

        Through :meth:`_mark_entry`, so a recorded outcome is never replaced.
        No watermark is touched.
        """
        now_iso = self._now_iso()

        def _mutate(idx: Index) -> None:
            self._mark_entry(
                idx, message_id, outcome=outcome, closed_at=now_iso, token_fp=token_fp
            )

        mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock_path)

    def apply_relay(self, message_id: int, *, force: bool = False) -> dict[str, Any]:
        """``claude-questions --apply-relay ID [--force]`` (architecture §7).

        :meth:`settle_from_relay` for one message id, whatever the reconcile
        pass would have selected.  An entry that already has an outcome is
        left alone (``result: unchanged``) unless *force*.  Safe while a
        listener runs: the index and the queue file each take their own lock,
        and the apply is idempotent on the message id.

        Returns ``{"message_id", "found", "qid", "workspace_id", "result",
        "outcome", "closed_at", "file", "state", "feed", "error"}``: ``result``
        is what this call did (``not_found`` for an id with no index entry),
        ``outcome`` the entry's recorded outcome afterwards, and ``file`` the
        queue file that holds the answer, when it does.
        """
        entry = read_index(self.index_path).messages.get(str(message_id))
        out: dict[str, Any] = {
            "message_id": message_id,
            "found": entry is not None,
            "qid": entry.qid if entry else None,
            "workspace_id": entry.workspace_id if entry else "",
            "result": "",
            "outcome": entry.outcome if entry else None,
            "closed_at": entry.closed_at if entry else None,
            "file": "",
            "state": "",
            "feed": "",
            "error": "",
        }
        if entry is None:
            out["result"] = "not_found"
            out["error"] = f"relay #{message_id} has no entry in {self.index_path}"
            return out
        if entry.outcome is not None and not force:
            out["result"] = "unchanged"
            return out

        settled = self.settle_from_relay(message_id, entry, force=force)
        out.update({k: settled[k] for k in ("result", "state", "feed", "error")})
        after = read_index(self.index_path).messages.get(str(message_id))
        if after is not None:
            out["outcome"] = after.outcome
            out["closed_at"] = after.closed_at
        if out["result"] in ("applied", "already") and entry.qid:
            out["file"] = self._queue_file(entry)
        return out

    @staticmethod
    def _queue_file(entry: IndexEntry) -> str:
        """The queue file the entry's answer goes to, re-resolved now."""
        try:
            root = Path(resolve_target(entry).root)
        except Exception:  # noqa: BLE001 — the recorded root is the fallback
            root = Path(entry.root)
        return str(root / entry.rel_path) if entry.rel_path else str(root)

    # ── status (task §5) ──

    def status_dict(self) -> dict[str, Any]:
        """Everything ``--status`` prints.  Never token material."""
        index = read_index(self.index_path)
        pending = sorted(index.pending, key=lambda p: p.first_failed_at or "")
        oldest = pending[0] if pending else None
        return {
            "pid": os.getpid(),
            "started_at": self.started_at,
            "updated_at": self._now_iso(),
            "cycles": self.cycles,
            "watermark": index.watermark,
            "feeds": [
                feed.public(
                    feed_watermark(index, feed.fingerprint),
                    feed_seq_watermark(index, feed.fingerprint),
                )
                for feed in self.feeds
            ],
            "last_applied": self.last_applied,
            "reconcile": {
                "interval": self.config.reconcile_interval,
                "last": self.last_reconcile,
            },
            "pending_count": len(index.pending),
            "oldest_pending": (
                {
                    "message_id": oldest.message_id,
                    "attempts": oldest.attempts,
                    "first_failed_at": oldest.first_failed_at,
                    "last_error": oldest.last_error,
                }
                if oldest is not None
                else None
            ),
            "config": self.config.redacted(),
            "index_path": str(self.index_path),
            "sync_pending": [
                {k: v for k, v in item.items() if k != "key"} for item in self.sync_pending
            ],
        }

    def write_status(self) -> None:
        """Refresh the status file; a failure here must never stop the loop."""
        try:
            _atomic_write_json(self.status_path, self.status_dict())
        except Exception as exc:  # noqa: BLE001 — diagnostics never stop the loop
            logger.debug("could not write status file %s: %s", self.status_path, exc)


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _sidecar_path(store: qs.QuestionsStore, qid: str) -> Path:
    """Where :meth:`Listener._sidecar` writes the answer for *qid*."""
    return store.answered_dir / f"{qid}.md"


def _cites_message(text: str, message_id: int) -> bool:
    """True when *text* holds an answer block citing relay *message_id*."""
    wanted = str(message_id)
    for line in text.split("\n"):
        m = qs.ANSWER_MARKER_RE.match(line)
        if m is not None and m.group(1) == wanted:
            return True
    return False


def _parse_iso(value: str) -> float | None:
    """Parse a UTC ISO-8601 stamp to epoch seconds; ``None`` when unparseable."""
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# ── Single instance (task §1) ─────────────────────────────────────────────────


def acquire_single_instance(path: Path | None = None):
    """Take the listener lock, or return ``None`` when another copy holds it.

    Returns the open file handle — keep a reference for the process lifetime;
    dropping it releases the lock.  A second copy exiting cleanly is the whole
    point: two listeners would double-apply.
    """
    target = path if path is not None else LISTEN_LOCK_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = open(target, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except OSError:
        pass
    return handle


def listener_running(path: Path | None = None) -> bool:
    """True when some other process holds the listener lock.

    ``--status`` cannot hold the lock, so it probes it instead: if the lock can
    be taken, nothing is listening — which is the single most useful line the
    diagnostic can print when an answer "didn't arrive".
    """
    target = path if path is not None else LISTEN_LOCK_PATH
    if not target.exists():
        return False
    try:
        handle = open(target, "a+")
    except OSError:
        return False
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


# ── ``--status`` rendering ────────────────────────────────────────────────────


def read_status(path: Path | None = None) -> dict[str, Any] | None:
    """The last status snapshot the loop wrote, or ``None``."""
    target = path if path is not None else STATUS_PATH
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _format_reconcile(status: dict[str, Any] | None, cfg_view: dict[str, Any] | None) -> str:
    """The ``reconcile:`` line: the interval, and the last pass and its counts."""
    block = (status or {}).get("reconcile")
    block = block if isinstance(block, dict) else {}
    interval = (cfg_view or {}).get("reconcile_interval", block.get("interval"))
    if interval == 0:
        return "  reconcile:      off ([questions_listen] reconcile_interval = 0)"
    head = f"  reconcile:      every {interval}s; " if interval else "  reconcile:      "
    last = block.get("last")
    if not isinstance(last, dict):
        return head + "last (none yet)"
    return head + (
        f"last {last.get('at', '?')}"
        f"  probed={last.get('probed', 0)} applied={last.get('applied', 0)}"
        f" recorded={last.get('recorded', 0)} missing={last.get('missing', 0)}"
    )


def format_status(
    status: dict[str, Any] | None,
    index: Index,
    *,
    running: bool,
    config: ListenConfig | None = None,
) -> str:
    """Render ``--status`` for a human.

    Takes the status file *and* the index: the index is the truth about the
    watermark and the pending backlog even when the loop is dead, which is
    precisely when someone runs this.
    """
    lines: list[str] = ["questions-listen"]
    lines.append(f"  running:        {'yes' if running else 'no'}")

    cfg_view: dict[str, Any] | None = None
    if config is not None:
        cfg_view = config.redacted()
    elif status is not None and isinstance(status.get("config"), dict):
        cfg_view = status["config"]

    if cfg_view is not None:
        if cfg_view.get("enabled"):
            lines.append("  enabled:        yes")
        else:
            lines.append(
                "  enabled:        no — ./install.sh enable questions-listen"
            )
        lines.append(f"  server_url:     {cfg_view.get('server_url') or '(unset)'}")
        lines.append(f"  config:         {cfg_view.get('config_path') or '(none)'}")
        lines.append(
            f"  poll/attempts:  {cfg_view.get('poll_seconds')}s / "
            f"{cfg_view.get('max_attempts')}"
        )
        for err in cfg_view.get("errors") or []:
            lines.append(f"  config warning: {err}")

    lines.append(f"  watermark:      {index.watermark}")

    feeds = (status or {}).get("feeds") or []
    if feeds:
        lines.append("  feeds:")
        for feed in feeds:
            if not isinstance(feed, dict):
                continue
            fingerprint = str(feed.get("fingerprint", "?"))
            seq = feed.get("seq_watermark")
            if seq is None:
                # A status file written before epic 51: the index still knows.
                seq = feed_seq_watermark(index, fingerprint)
            line = (
                f"    {fingerprint}  {feed.get('state', '?'):<13}"
                f" watermark={feed.get('watermark', 0)} seq_watermark={seq}"
            )
            if feed.get("cursor"):
                line += f"  cursor={feed['cursor']}"
            if feed.get("last_poll_at"):
                line += f"  last_poll={feed['last_poll_at']}"
            lines.append(line)
            if feed.get("last_error"):
                lines.append(f"      last error: {feed['last_error']}")
    elif cfg_view is not None:
        for fingerprint in cfg_view.get("feeds") or []:
            lines.append(
                f"    {fingerprint}  (never polled)"
                f" watermark={feed_watermark(index, fingerprint)}"
                f" seq_watermark={feed_seq_watermark(index, fingerprint)}"
            )

    last = (status or {}).get("last_applied")
    if isinstance(last, dict):
        lines.append(
            "  last applied:   "
            f"{last.get('qid') or '(ack)'} "
            f"({last.get('workspace_id', '?')}/{last.get('rel_path', '')}) "
            f"relay #{last.get('message_id', '?')} at {last.get('applied_at', '?')}"
        )
    else:
        lines.append("  last applied:   (none)")

    lines.append(_format_reconcile(status, cfg_view))

    for item in (status or {}).get("sync_pending") or []:
        if isinstance(item, dict):
            lines.append(
                f"  git sync owed:  {item.get('workspace_id', '?')} "
                f"({item.get('root', '?')}) — {item.get('reason') or 'no reason recorded'}"
            )

    lines.append(f"  pending:        {len(index.pending)}")
    if index.pending:
        oldest = sorted(index.pending, key=lambda p: p.first_failed_at or "")[0]
        lines.append(
            f"    oldest: relay #{oldest.message_id} attempts={oldest.attempts}"
            f" since={oldest.first_failed_at or '?'}"
        )
        lines.append(f"    last error: {oldest.last_error or '(none)'}")

    if status is not None and status.get("updated_at"):
        lines.append(f"  status file:    updated {status['updated_at']}")
    elif status is None:
        lines.append("  status file:    (never written)")

    return "\n".join(lines)
