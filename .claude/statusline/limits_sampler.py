"""Plan-meter sampler for the status line (epic 55, architecture section 2.1).

``observe`` is called by ``statusline.py`` on every refresh of a claude
subscription session. It records changes of the account-wide plan meter
(``rate_limits``) into an outbox that ``claude-limits sync`` later pushes.

Stdlib only. Never raises, prints nothing. The repo copy is inert: it writes
nothing unless ``CLAUDE_LIMITS_STATE_DIR`` is set or this file is the
installed statusline copy: ``~/.claude/statusline`` or, with
``CLAUDE_CONFIG_DIR`` set, ``$CLAUDE_CONFIG_DIR/statusline`` (architecture 2, rev 3).
"""

import hashlib
import json
import os
import re
import sys
import time
from typing import Any, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

GATE_SECONDS = 300
SYNC_INTERVAL_SECONDS = 300
ROOT_REFRESH_SECONDS = 86400


def _is_installed_copy(file: str = __file__) -> bool:
    """Architecture 2 (rev 3): this file is an installed statusline copy.

    Accepted: ``~/.claude/statusline`` and, with ``CLAUDE_CONFIG_DIR`` set, also
    ``$CLAUDE_CONFIG_DIR/statusline`` (a second config dir may point its
    ``statusLine`` at the shared install).
    """
    try:
        here = os.path.realpath(os.path.dirname(file))
        installed = [os.path.join(os.path.expanduser("~"), ".claude", "statusline")]
        cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        if cfg:
            installed.append(os.path.join(cfg, "statusline"))
        return any(here == os.path.realpath(d) for d in installed)
    except Exception:
        return False


_INSTALLED = _is_installed_copy()


def _state_dir() -> Optional[str]:
    override = os.environ.get("CLAUDE_LIMITS_STATE_DIR")
    if override:
        return override
    if not _INSTALLED:
        return None
    return os.path.join(os.path.expanduser("~"), ".local", "state", "claude-limits")


def _machine() -> str:
    name = os.environ.get("CLAUDE_LIMITS_MACHINE")
    if not name:
        import socket
        name = socket.gethostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9._-]", "", name)[:64] or "unknown"


def _account_file() -> str:
    """This process's account file (same rules as ``limits_lib.paths()``)."""
    path = os.environ.get("CLAUDE_LIMITS_CLAUDE_JSON")
    if not path:
        cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        path = (os.path.join(cfg, ".claude.json") if cfg
                else os.path.join(os.path.expanduser("~"), ".claude.json"))
    return os.path.abspath(path)


def _projects_dir() -> str:
    """This process's transcript root (same rules as ``limits_lib.paths()``)."""
    path = os.environ.get("CLAUDE_LIMITS_PROJECTS_DIR")
    if not path:
        cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        base = cfg if cfg else os.path.join(os.path.expanduser("~"), ".claude")
        path = os.path.join(base, "projects")
    return os.path.abspath(path)


def _account() -> str:
    path = _account_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            uuid = json.load(f)["oauthAccount"]["accountUuid"]
        if not isinstance(uuid, str) or not uuid:
            return "unknown"
        return hashlib.sha256(uuid.encode()).hexdigest()[:12]
    except Exception:
        return "unknown"


def _num(x: Any) -> Optional[float]:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return x if x == x else None  # reject NaN


def _part(block: Any) -> tuple:
    """Return (pct, resets_at) for one rate-limit block, or (None, None)."""
    if not isinstance(block, dict):
        return (None, None)
    pct = _num(block.get("used_percentage"))
    if pct is None:
        return (None, None)
    resets = _num(block.get("resets_at"))
    return (pct, int(resets) if resets is not None else None)


def _read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json_atomic(path: str, data: Any) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _iso(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


class _Lock:
    """flock on samples.lock; a no-op without fcntl."""

    def __init__(self, state: str):
        self.path = os.path.join(state, "samples.lock")
        self.f = None

    def __enter__(self):
        if fcntl is not None:
            self.f = open(self.path, "a")
            fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.f is not None:
            self.f.close()  # closing releases the flock
        return False


def _append_sample(state: str, line: dict) -> None:
    data = json.dumps(line, separators=(",", ":")) + "\n"
    with open(os.path.join(state, "samples.jsonl"), "a", encoding="utf-8") as f:
        f.write(data)


def _grew(cur: Any, prev: Any) -> bool:
    c, p = _num(cur), _num(prev)
    return c is not None and p is not None and c > p


def _record(state: str, key: str, values: list, mark: list, version: Any,
            now: float) -> None:
    """Steps 2-5: session state, baseline, classification, machine gate."""
    session_path = os.path.join(state, "sessions", key + ".json")
    prev = _read_json(session_path)
    if not isinstance(prev, dict):
        prev = None

    if prev is None or prev.get("mark") != mark or prev.get("values") != values:
        os.makedirs(os.path.dirname(session_path), exist_ok=True)
        _write_json_atomic(session_path,
                           {"mark": mark, "values": values, "seen_at": now})
    if prev is None:
        return

    pmark = prev.get("mark")
    if not isinstance(pmark, list) or len(pmark) != 2:
        pmark = [None, None]
    fresh = _grew(mark[0], pmark[0]) or _grew(mark[1], pmark[1])
    changed = values != prev.get("values")
    if not (fresh or changed):
        return

    os.makedirs(state, exist_ok=True)
    afile = _account_file()
    gate_path = os.path.join(state, "sampler.json")
    with _Lock(state):
        # Gate read, append and gate rewrite are one critical section. The
        # gate has one entry per account file; it never reads the file itself.
        by_file = _gate_entries(_read_json(gate_path))
        entry = by_file.get(afile)
        if isinstance(entry, dict) and entry.get("values") == values:
            written = _num(entry.get("written_at"))
            if written is not None and now - written < GATE_SECONDS:
                return

        observed_at = _iso(now)
        sid_src = f"{_machine()}|{key}|{observed_at}|{tuple(values)}"
        line = {
            "sample_id": hashlib.sha256(sid_src.encode()).hexdigest()[:24],
            "observed_at": observed_at,
            "session_key": key,
            "account": _account(),
            "fresh": fresh,
            "changed": changed,
            "five_hour_pct": values[0],
            "five_hour_resets_at": values[1],
            "seven_day_pct": values[2],
            "seven_day_resets_at": values[3],
            "cc_version": version if isinstance(version, str) else None,
        }
        _append_sample(state, line)
        by_file[afile] = {"values": values, "written_at": now}
        _write_json_atomic(gate_path, {"by_account_file": by_file})


def _gate_entries(gate: Any) -> dict:
    """The per-account-file entries; an old-format or corrupt file reads as empty."""
    if isinstance(gate, dict) and isinstance(gate.get("by_account_file"), dict):
        return dict(gate["by_account_file"])
    return {}


def _roots_list(data: Any) -> list:
    """The valid entries of a ``roots.json`` document (corrupt reads as empty)."""
    out = []
    if isinstance(data, dict) and isinstance(data.get("roots"), list):
        for r in data["roots"]:
            if (isinstance(r, dict) and isinstance(r.get("projects_dir"), str)
                    and isinstance(r.get("account_file"), str)
                    and _num(r.get("last_seen")) is not None):
                out.append(r)
    return out


def _find_root(roots: list, pair: tuple) -> Optional[dict]:
    for r in roots:
        if (r["projects_dir"], r["account_file"]) == pair:
            return r
    return None


def _register_root(state: str, now: float) -> None:
    """Step 7 (architecture 2.7): make sure ``roots.json`` holds this process's pair.

    Writes only when the pair is missing or its ``last_seen`` is over a day old.
    The common case is one small read. The write re-reads inside the lock.
    """
    path = os.path.join(state, "roots.json")
    pair = (_projects_dir(), _account_file())
    mine = _find_root(_roots_list(_read_json(path)), pair)
    if mine is not None and now - _num(mine["last_seen"]) <= ROOT_REFRESH_SECONDS:
        return
    os.makedirs(state, exist_ok=True)
    with _Lock(state):
        roots = _roots_list(_read_json(path))
        mine = _find_root(roots, pair)
        if mine is not None and now - _num(mine["last_seen"]) <= ROOT_REFRESH_SECONDS:
            return
        if mine is None:
            roots.append({"projects_dir": pair[0], "account_file": pair[1],
                          "last_seen": now})
        else:
            mine["last_seen"] = now
        _write_json_atomic(path, {"roots": roots})


def _maybe_spawn(state: str, now: float) -> None:
    """Step 6: start a detached sync when the stamp is missing or stale."""
    stamp = os.path.join(state, "sync.stamp")
    try:
        mtime = os.stat(stamp).st_mtime
        # A stamp dated far in the future (clock step) is stale, not fresh.
        if mtime <= now + 60 and now - mtime < SYNC_INTERVAL_SECONDS:
            return
    except FileNotFoundError:
        pass
    cli = os.environ.get("CLAUDE_LIMITS_CLI")
    if not cli:
        if os.environ.get("CLAUDE_LIMITS_STATE_DIR"):
            return  # a redirected state dir never starts the real CLI
        cli = os.path.join(os.path.expanduser("~"), ".claude", "bin", "claude-limits")
    if not os.path.isfile(cli):
        return
    os.makedirs(state, exist_ok=True)
    with open(stamp, "a"):
        pass
    os.utime(stamp, (now, now))
    import subprocess
    subprocess.Popen([sys.executable, cli, "sync", "--quiet"],
                     start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True)


def observe(status_input: Any, provider: str, billing: str,
            now: Optional[float] = None) -> None:
    """Sample the plan meter. Never raises, prints nothing."""
    try:
        if provider != "claude" or billing != "subscription":
            return
        state = _state_dir()
        if state is None:
            return
        if now is None:
            now = time.time()
        try:
            _register_root(state, now)   # before the rate_limits check
        except Exception:
            pass
        if not isinstance(status_input, dict):
            return
        rl = status_input.get("rate_limits")
        if not isinstance(rl, dict):
            return
        five = _part(rl.get("five_hour"))
        seven = _part(rl.get("seven_day"))
        if five[0] is None and seven[0] is None:
            return
        session_id = status_input.get("session_id")
        if not session_id:
            return
        key = hashlib.sha256(str(session_id).encode()).hexdigest()[:12]
        values = [five[0], five[1], seven[0], seven[1]]
        cost = status_input.get("cost")
        if not isinstance(cost, dict):
            cost = {}
        mark = [_num(cost.get("total_api_duration_ms")),
                _num(cost.get("total_cost_usd"))]
        try:
            _record(state, key, values, mark, status_input.get("version"), now)
        except Exception:
            pass
        try:
            _maybe_spawn(state, now)
        except Exception:
            pass
    except Exception:
        pass
