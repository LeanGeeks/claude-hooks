#!/usr/bin/env python3
"""Mirror Claude Code's pending timers for the status line (task 59).

``CronCreate`` jobs and the ``/loop`` ``ScheduleWakeup`` live in Claude Code's
memory only — the status line command cannot see them. This hook mirrors them
into one small JSON file per session, ``~/.claude/timers/<key>.json``, where
``<key>`` is ``sha256(session_id)[:16]`` — the same key ``statusline.py``'s
``_safe_session_key`` builds (the helper is duplicated here on purpose: the
installed hook and the installed status line live in different directories).
The file path and the JSON schema below are the contract between the two.

Hook events (all fail-open, silent on stdout, no CLI flags — the payload's
``hook_event_name`` decides):

- ``PostToolUse`` ``CronCreate``     add or replace the job by id
- ``PostToolUse`` ``CronDelete``     drop the job by id
- ``PostToolUse`` ``CronList``       reconcile: ``crons`` becomes exactly the
                                     returned jobs, minus the pending wakeup's
                                     own job (a ``/loop`` wakeup *is* a
                                     session-only cron, and must not be
                                     counted next to the ``wakeup`` object)
- ``PostToolUse`` ``ScheduleWakeup`` set the single ``wakeup`` object (a second
                                     call replaces the first); ``stop: true``
                                     clears it
- ``SessionStart`` startup/resume    session-only timers died with the old
                                     process: drop non-durable crons and the
                                     wakeup
- ``SessionStart`` clear             ``/clear`` keeps every job and the pending
                                     wakeup alive but changes the session id:
                                     adopt the mirror parked by ``SessionEnd``
                                     ``clear`` (same cwd, within 30 s)
- ``SessionEnd``                     delete the mirror — except ``reason ==
                                     "clear"``, which renames it to
                                     ``pending-clear-<cwd hash>.json`` for the
                                     immediately following ``SessionStart``
                                     ``clear`` to adopt
- ``SessionStart`` (any source)      also sweep mirrors untouched for 30 days

Subagents (task 59 §Facts O3) have the cron tools but not ``ScheduleWakeup``;
their calls fire this hook with the parent's ``session_id``, so their jobs land
in the parent's mirror. The extra ``agent_id`` field is simply ignored.

Writes are atomic (temp file + ``os.replace``) under an ``fcntl`` lock on
``~/.claude/timers/.lock`` — parallel tool calls run this hook concurrently.
The lock is non-blocking with a bounded retry (~2 s): a stuck holder costs
this hook its update, never the tool call. A mirror left with no crons and
no wakeup is deleted rather than written.
Every error exits 0 with no stdout; errors are logged to
``~/.claude/timers_hook_debug.log`` only when ``CLAUDE_HOOK_DEBUG=1``. The
state directory can be moved with ``CLAUDE_TIMERS_STATE_DIR`` (tests).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import time

MIRROR_VERSION = 1
SWEEP_SECONDS = 30 * 86400          # mirrors untouched for 30 days are garbage
ADOPT_WINDOW_SECONDS = 30.0         # /clear's SessionStart lands ~250 ms later
SEVEN_DAYS_SECONDS = 7 * 86400      # fallback expiry for recurring jobs
LABEL_MAX_CHARS = 60
LOCK_RETRY_SECONDS = 0.025          # flock retry cadence
LOCK_WAIT_SECONDS = 2.0             # total give-up budget; never block a tool call

# Imports are kept deliberately minimal (no tempfile/pathlib/typing — together
# they cost more interpreter start-up time than this hook's own work): the hook
# runs on every cron/wakeup tool call and must never slow one down.


def state_dir() -> str:
    # Same resolution on both sides of the contract (statusline.py duplicates
    # this): env override first, so tests never touch ~/.claude/timers.
    return os.environ.get("CLAUDE_TIMERS_STATE_DIR") \
        or os.path.join(os.path.expanduser("~"), ".claude", "timers")


def _session_key(session_id: str) -> str:
    # Duplicated from statusline.py's _safe_session_key: the installed hook and
    # the installed status line live in different dirs and must not import
    # across them.
    return hashlib.sha256(session_id.encode()).hexdigest()[:16]


def _cwd_key(cwd: str) -> str:
    return hashlib.sha256(cwd.encode()).hexdigest()[:16]


def mirror_path(session_id: str) -> str:
    return os.path.join(state_dir(), f"{_session_key(session_id)}.json")


def pending_clear_path(cwd: str) -> str:
    return os.path.join(state_dir(), f"pending-clear-{_cwd_key(cwd)}.json")


def _debug(message: str) -> None:
    if os.environ.get("CLAUDE_HOOK_DEBUG", "") != "1":
        return
    try:
        log_dir = os.path.join(os.path.expanduser("~"), ".claude")
        os.makedirs(log_dir, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(os.path.join(log_dir, "timers_hook_debug.log"), "a") as f:
            f.write(f"{stamp} pid={os.getpid()} {message}\n")
    except Exception:
        pass


def _epoch_seconds(value) -> float | None:
    """Epoch-ms value (int or float, possibly fractional ms) as epoch seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) / 1000.0
    except (TypeError, ValueError, OverflowError):
        return None


def _first_line(text, limit: int = LABEL_MAX_CHARS) -> str:
    if not isinstance(text, str):
        return ""
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    return line[:limit]


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    return default


# ---------------------------------------------------------------------------
# Mirror I/O
# ---------------------------------------------------------------------------

def empty_mirror(session_id: str, now: float) -> dict:
    return {"v": MIRROR_VERSION, "session_id": session_id, "updated_at": now,
            "crons": [], "wakeup": None}


def read_mirror(session_id: str) -> dict | None:
    try:
        with open(mirror_path(session_id)) as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("v") != MIRROR_VERSION \
            or not isinstance(data.get("crons"), list):
        return None
    return data


def write_mirror(session_id: str, data: dict) -> None:
    # Atomic like statusline.py's _atomic_write_json, but without tempfile's
    # import cost: a unique temp name (pid + monotonic ns) then os.replace.
    path = mirror_path(session_id)
    tmp = f"{path}.tmp{os.getpid()}.{time.monotonic_ns()}"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _persist_mirror(session_id: str, mirror: dict, now: float) -> None:
    """Store the mirror, or delete the file when nothing is left in it.

    An event that leaves no ``crons`` and no ``wakeup`` carries no
    information: the file is removed rather than written, and no file is
    created for a session whose timers are all gone.
    """
    mirror["updated_at"] = now
    if not mirror["crons"] and mirror.get("wakeup") is None:
        _unlink(mirror_path(session_id))
        return
    write_mirror(session_id, mirror)


class LockBusy(Exception):
    """The timers ``.lock`` did not free up within ``LOCK_WAIT_SECONDS``."""


class MirrorLock:
    """Exclusive lock over every read-modify-write of the timers directory.

    Non-blocking ``flock`` in a bounded retry (~25 ms between tries, ~2 s
    total): the hook must never block or slow a tool call, so a stuck holder
    (SIGSTOP, D-state; an ordinary death releases the lock) costs this hook
    its update, not the session. The caller treats ``LockBusy`` as a no-op.
    """

    def __enter__(self):
        os.makedirs(state_dir(), exist_ok=True)
        self.fd = os.open(os.path.join(state_dir(), ".lock"),
                          os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise LockBusy(
                        f"timers .lock busy for {LOCK_WAIT_SECONDS:g}s")
                time.sleep(LOCK_RETRY_SECONDS)

    def __exit__(self, *exc):
        os.close(self.fd)
        return False


# ---------------------------------------------------------------------------
# Event handlers (caller holds the lock)
# ---------------------------------------------------------------------------

def _job_from_create(tool_input: dict, tool_response: dict, now: float) -> dict | None:
    job_id = tool_response.get("id") or tool_input.get("id")
    if not isinstance(job_id, str) or not job_id:
        return None
    recurring = tool_response.get("recurring")
    if not isinstance(recurring, bool):
        recurring = _as_bool(tool_input.get("recurring"))
    created_at = now
    expires_at = None
    max_age = _epoch_seconds(tool_response.get("maxAgeMs")) \
        if tool_response.get("maxAgeMs") is not None else None
    if max_age is not None:
        expires_at = created_at + max_age
    elif recurring:
        expires_at = created_at + SEVEN_DAYS_SECONDS
    cron = tool_input.get("cron")
    human = tool_response.get("humanSchedule")
    return {
        "id": job_id,
        "cron": cron if isinstance(cron, str) else "",
        "human": human if isinstance(human, str) else (cron if isinstance(cron, str) else ""),
        "recurring": recurring,
        "durable": _as_bool(tool_response.get("durable")),
        "next_fire_at": _epoch_seconds(tool_response.get("nextFireAt")),
        "created_at": created_at,
        "expires_at": expires_at,
        "label": _first_line(tool_input.get("prompt")),
    }


def _job_from_list(job: dict, known: dict | None, now: float) -> dict | None:
    """A CronList job entry, keeping created_at/expires_at of a known record."""
    if not isinstance(job, dict):
        return None
    job_id = job.get("id")
    if not isinstance(job_id, str) or not job_id:
        return None
    cron = job.get("cron")
    human = job.get("humanSchedule")
    recurring = _as_bool(job.get("recurring"))
    if known is not None:
        label = job.get("prompt") if isinstance(job.get("prompt"), str) \
            else known.get("label", "")
        return {
            "id": job_id,
            "cron": cron if isinstance(cron, str) else known.get("cron", ""),
            "human": human if isinstance(human, str) else known.get("human", ""),
            "recurring": recurring,
            "durable": _as_bool(job.get("durable"), _as_bool(known.get("durable"))),
            "next_fire_at": _epoch_seconds(job.get("nextFireAt")),
            "created_at": known.get("created_at", now),
            "expires_at": known.get("expires_at"),
            "label": label,
        }
    expires_at = now + SEVEN_DAYS_SECONDS if recurring else None
    return {
        "id": job_id,
        "cron": cron if isinstance(cron, str) else "",
        "human": human if isinstance(human, str) else (cron if isinstance(cron, str) else ""),
        "recurring": recurring,
        "durable": _as_bool(job.get("durable")),
        "next_fire_at": _epoch_seconds(job.get("nextFireAt")),
        "created_at": now,
        "expires_at": expires_at,
        "label": _first_line(job.get("prompt")),
    }


def _is_wakeup_own_job(job: dict, wakeup: dict | None) -> bool:
    """True when a CronList job *is* the pending wakeup's own cron job.

    A ``/loop`` wakeup is implemented as a session-only cron job (§Facts F8):
    same ``scheduledTaskId``, ``nextFireAt`` == the wakeup's ``scheduledFor``.
    Reconcile must not add it next to the ``wakeup`` object. A user job made
    for the same minute is already in ``crons`` by id from its ``CronCreate``,
    so it survives this check.
    """
    if not isinstance(wakeup, dict) or not isinstance(job, dict):
        return False
    fire_at = wakeup.get("fire_at")
    next_fire = _epoch_seconds(job.get("nextFireAt"))
    if not isinstance(fire_at, (int, float)) or next_fire is None:
        return False
    return abs(next_fire - float(fire_at)) <= 0.0015   # ~1 ms of float slack


def handle_post_tool_use(payload: dict, now: float) -> None:
    session_id = payload.get("session_id")
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    tool_response = payload.get("tool_response") if isinstance(payload.get("tool_response"), dict) else {}

    mirror = read_mirror(session_id) or empty_mirror(session_id, now)

    if tool == "CronCreate":
        job = _job_from_create(tool_input, tool_response, now)
        if job is None:
            return
        crons = [c for c in mirror["crons"] if isinstance(c, dict) and c.get("id") != job["id"]]
        crons.append(job)
        mirror["crons"] = crons
    elif tool == "CronDelete":
        job_id = tool_input.get("id") or tool_response.get("id")
        mirror["crons"] = [c for c in mirror["crons"]
                           if not (isinstance(c, dict) and c.get("id") == job_id)]
    elif tool == "CronList":
        jobs = tool_response.get("jobs")
        if not isinstance(jobs, list):
            # A failed CronList (no response, or a plain error string) must
            # not reconcile the mirror to empty: no jobs arrived, so there is
            # nothing to reconcile against. No write.
            return
        known = {c.get("id"): c for c in mirror["crons"] if isinstance(c, dict)}
        crons = []
        for job in jobs:
            if _is_wakeup_own_job(job, mirror.get("wakeup")) \
                    and job.get("id") not in known:
                continue        # the wakeup object already covers this job
            entry = _job_from_list(job, known.get(job.get("id")), now)
            if entry is not None:
                crons.append(entry)
        mirror["crons"] = crons
    elif tool == "ScheduleWakeup":
        if _as_bool(tool_input.get("stop")):
            mirror["wakeup"] = None
        else:
            fire_at = _epoch_seconds(tool_response.get("scheduledFor"))
            if fire_at is None:
                return
            mirror["wakeup"] = {
                "fire_at": fire_at,
                "set_at": now,
                "label": _first_line(tool_input.get("reason")),
            }
    else:
        return                  # not one of ours: leave the mirror alone

    _persist_mirror(session_id, mirror, now)


def handle_session_start(payload: dict, now: float) -> None:
    session_id = payload.get("session_id")
    source = payload.get("source")
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""

    if source in ("startup", "resume"):
        # The restart killed every session-only timer (§Facts F1).
        mirror = read_mirror(session_id)
        if mirror is not None:
            mirror["crons"] = [c for c in mirror["crons"]
                               if isinstance(c, dict) and _as_bool(c.get("durable"))]
            mirror["wakeup"] = None
            _persist_mirror(session_id, mirror, now)
    elif source == "clear":
        _adopt_pending_clear(payload, session_id, cwd, now)
    # compact: jobs and the wakeup survive; nothing to do.


def _adopt_pending_clear(payload: dict, session_id: str, cwd: str, now: float) -> None:
    path = pending_clear_path(cwd)
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception:
        return
    cleared_at = data.get("pending_clear_at") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("v") != MIRROR_VERSION \
            or not isinstance(cleared_at, (int, float)) \
            or now - float(cleared_at) > ADOPT_WINDOW_SECONDS:
        return                      # stale or foreign: never adopt late
    # /clear keeps the jobs and the pending wakeup alive under the new id.
    data.pop("pending_clear_at", None)
    data["session_id"] = session_id
    try:
        _persist_mirror(session_id, data, now)
        os.unlink(path)
    except Exception:
        pass


def handle_session_end(payload: dict, now: float) -> None:
    session_id = payload.get("session_id")
    path = mirror_path(session_id)
    if payload.get("reason") == "clear":
        # Park the mirror for the SessionStart "clear" that follows in a few
        # hundred milliseconds: the jobs survive under a NEW session id.
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        data["pending_clear_at"] = now
        pending = pending_clear_path(payload.get("cwd") if isinstance(payload.get("cwd"), str) else "")
        try:
            existing_fresh = False
            try:
                with open(pending) as f:
                    parked = json.load(f)
                cleared = parked.get("pending_clear_at") if isinstance(parked, dict) else None
                existing_fresh = isinstance(cleared, (int, float)) \
                    and now - float(cleared) <= ADOPT_WINDOW_SECONDS
            except Exception:
                existing_fresh = False
            if existing_fresh:
                # Another session in this cwd cleared moments ago and its
                # adopter has not landed yet. Its mirror wins (first clear,
                # first adopt); ours is dropped rather than overwriting it —
                # a missing timer beats showing another session's timers.
                _unlink(path)
                return
            tmp = f"{pending}.tmp{os.getpid()}.{time.monotonic_ns()}"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, pending)
            _unlink(path)
        except Exception:
            pass
        return
    _unlink(path)


def sweep(now: float) -> None:
    """Delete mirrors untouched for 30 days. Never touches .lock. Never raises."""
    try:
        names = os.listdir(state_dir())
    except Exception:
        return
    for name in names:
        if not (name.endswith(".json") or ".json.tmp" in name):
            continue
        path = os.path.join(state_dir(), name)
        try:
            if now - os.path.getmtime(path) > SWEEP_SECONDS:
                _unlink(path)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

HANDLED_EVENTS = ("PostToolUse", "SessionStart", "SessionEnd")
HANDLED_TOOLS = ("CronCreate", "CronDelete", "CronList", "ScheduleWakeup")


def handle_event(payload: dict) -> None:
    now = time.time()
    event = payload.get("hook_event_name")
    # Gate before touching anything: an unknown event, a tool this hook does
    # not mirror, or a payload without a session to key on must not create
    # the state directory, take the lock, or sweep.
    if event not in HANDLED_EVENTS:
        return
    if event == "PostToolUse" and payload.get("tool_name") not in HANDLED_TOOLS:
        return
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    if event == "SessionStart":
        sweep(now)
    try:
        with MirrorLock():
            if event == "PostToolUse":
                handle_post_tool_use(payload, now)
            elif event == "SessionStart":
                handle_session_start(payload, now)
            elif event == "SessionEnd":
                handle_session_end(payload, now)
    except LockBusy:
        # Fail open: the tool call is never blocked. Skip the update (no
        # write happened); noted only when CLAUDE_HOOK_DEBUG=1.
        _debug(f"lock busy after {LOCK_WAIT_SECONDS:g}s: {event} skipped, "
               "no write")


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            handle_event(payload)
    except Exception as exc:     # fail-open: never block or slow a tool call
        _debug(f"error: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
