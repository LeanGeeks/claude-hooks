"""Plan-limits tracking: the client library (epic 55, architecture section 2).

Installed as ``~/.claude/hooks/limits_lib.py``. The ``claude-limits`` CLI is a
thin argparse layer over it; the status line's ``limits_sampler`` keeps its own
small copy of the path and identity rules (the same environment names).

Stdlib only (architecture section 1): HTTP through ``urllib.request``, TOML
through ``tomllib`` with the ``tomli`` fallback.

Public API
----------
paths()                      every client path, each with its override (section 2)
machine()                    hostname's first label, or ``CLAUDE_LIMITS_MACHINE``
account(path=None)           first 12 hex of sha256(oauthAccount.accountUuid), or "unknown"
PRICING, price()             the dated list-price table (brd F7) and its USD/MTok lookup
open_local()                 ``local.sqlite``: files, seen, buckets, meta (section 2.2)
scan()                       the incremental transcript scanner (section 2.2), over every root
read_roots(), register_root()   the registry of transcript roots, ``roots.json`` (section 2.7)
push()                       outbox + dirty buckets -> POST /v1/usage/batch (section 2.3)
sync_lock(), sync()          one sync at a time; sync = scan, then push
pull()                       GET /v1/usage/export -> ``mirror.sqlite`` (section 2.4)
open_mirror(), mirror_upsert()   the mirror the report reads
status(), format_status()    section 2.6, as a dict and as text
format_scan/push/pull()      one-line summaries for the CLI

Privacy (architecture section 8): bucket rows are built field by field from
counts, ids and times. No content field of a transcript record is stored or
sent; ``project`` is a basename. The installation token is never logged,
printed, returned or stored here: relay error texts are redacted, and requests
refuse redirects so the bearer header cannot follow one to another host.
"""

from __future__ import annotations

import calendar
import datetime as _dt
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - exercised only on Python 3.9/3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        tomllib = None  # type: ignore[assignment]

# ── Environment overrides (architecture section 2; the sampler uses the same names) ──
STATE_DIR_ENV = "CLAUDE_LIMITS_STATE_DIR"
PROJECTS_DIR_ENV = "CLAUDE_LIMITS_PROJECTS_DIR"
CLAUDE_JSON_ENV = "CLAUDE_LIMITS_CLAUDE_JSON"
RELAY_CONFIG_ENV = "CLAUDE_LIMITS_RELAY_CONFIG"
MACHINE_ENV = "CLAUDE_LIMITS_MACHINE"
CLI_ENV = "CLAUDE_LIMITS_CLI"

# ── Limits and horizons ──
BUCKET_SECONDS = 300
BACKFILL_DAYS = 8.0
RETENTION_DAYS = 45
SESSION_STATE_MAX_AGE = 3 * 86400
HAIKU_LONG_PROMPT = 100_000
MAX_SAMPLES_PER_BATCH = 2000
MAX_BUCKETS_PER_BATCH = 5000
MAX_BATCHES = 20
HTTP_TIMEOUT = 10
OUTBOX_TRUNCATE_BYTES = 1 << 20
EXPORT_LIMIT = 5000
LOG_LINES = 200
SAMPLE_MAX_FUTURE = 24 * 3600

BATCH_PATH = "/v1/usage/batch"
EXPORT_PATH = "/v1/usage/export"

_READ_CHUNK = 4 << 20
_NEEDLE = b'"assistant"'
_INT_MAX = 2**62

COUNT_COLS = (
    "messages", "input", "output", "cache_read", "cache_write_5m",
    "cache_write_1h", "cache_write_other", "web_searches",
)
BUCKET_KEY_COLS = ("bucket_start", "account", "model", "kind", "variant", "project", "entrypoint")
SAMPLE_FIELDS = (
    "sample_id", "observed_at", "session_key", "account", "fresh", "changed",
    "five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at",
    "cc_version",
)

# ── Pricing (brd F7; architecture section 6.1) ──
#: USD per million tokens, by model id prefix. ``standard`` holds every token
#: class; ``fast`` holds only the input/output overrides (cache classes keep
#: their standard multiplier of the input price, "cache multipliers on top");
#: ``long`` is Haiku's tier for prompts over 100 k tokens. ``us_multiplier``
#: applies to every token class of a ``-us`` variant. ``web_search_usd`` is
#: per request.
PRICING: Dict[str, Any] = {
    "source": "https://platform.claude.com/docs/en/about-claude/pricing",
    "retrieved_at": "2026-12-03",
    "unit": "USD per million tokens",
    "us_multiplier": 1.1,
    "web_search_usd": 0.01,
    "models": {
        "claude-opus-5-5": {
            "standard": {"input": 4.0, "cache_write_5m": 5.0, "cache_write_1h": 8.0,
                         "cache_read": 0.20, "output": 20.0},
            "fast": {"input": 8.0, "output": 40.0},
        },
        "claude-sonnet-5-5": {
            "standard": {"input": 2.0, "cache_write_5m": 2.50, "cache_write_1h": 4.0,
                         "cache_read": 0.10, "output": 10.0},
        },
        "claude-haiku-5-5": {
            "standard": {"input": 0.10, "cache_write_5m": 0.125, "cache_write_1h": 0.20,
                         "cache_read": 0.01, "output": 0.50},
            "long": {"input": 0.50, "cache_write_5m": 0.625, "cache_write_1h": 1.0,
                     "cache_read": 0.05, "output": 2.50},
        },
        "claude-fable-5-2": {
            "standard": {"input": 8.0, "cache_write_5m": 10.0, "cache_write_1h": 16.0,
                         "cache_read": 0.20, "output": 40.0},
            "fast": {"input": 16.0, "output": 80.0},
        },
    },
}

_TOKEN_CLASSES = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")


def _pricing_entry(model: str) -> Optional[Dict[str, Any]]:
    """Longest ``PRICING`` key that is ``model`` or a prefix of it at a separator."""
    best = None
    for key in PRICING["models"]:
        if model == key or (model.startswith(key) and model[len(key)] in "-[@:"):
            if best is None or len(key) > len(best):
                best = key
    return PRICING["models"][best] if best is not None else None


def price(model: str, variant: str, cls: str) -> Optional[float]:
    """List price of one unit of count column ``cls``, in USD per million units.

    For the token classes the unit is a token (so this is USD/MTok). For
    ``cache_write_other`` it is the 5-minute write price (architecture 6.1
    prices it as one and the report flags it). For ``web_searches`` the unit
    is a request (``web_search_usd`` x 10^6), so every count column prices as
    ``count x price / 10^6``. The ``-us`` multiplier applies to the token
    classes only; web search is a flat per-request price.

    Returns None when the model has no ``PRICING`` entry or the variant has no
    tier for it (e.g. ``fast`` on Sonnet). An unknown ``cls`` is a ValueError.
    """
    if cls not in _TOKEN_CLASSES and cls not in ("cache_write_other", "web_searches"):
        raise ValueError(f"unknown count class: {cls!r}")
    if not isinstance(model, str) or not isinstance(variant, str):
        return None
    us = variant.endswith("-us")
    base = variant[:-3] if us else variant
    if base not in ("standard", "fast", "long"):
        return None
    entry = _pricing_entry(model)
    if entry is None or (base != "standard" and base not in entry):
        return None
    if cls == "web_searches":
        return PRICING["web_search_usd"] * 1_000_000
    eff = "cache_write_5m" if cls == "cache_write_other" else cls
    std = entry["standard"]
    if base == "standard":
        value = std[eff]
    elif base == "long":
        value = entry["long"][eff]
    elif eff in ("input", "output"):
        value = entry["fast"][eff]
    else:
        value = std[eff] / std["input"] * entry["fast"]["input"]
    if us:
        value *= PRICING["us_multiplier"]
    return round(value, 9)


# ── Paths and identity (architecture section 2) ──


class Paths(NamedTuple):
    state_dir: str
    projects_dir: str
    claude_json: str
    relay_config: str
    cli: str
    statusline_dir: str

    @property
    def samples(self) -> str:
        return os.path.join(self.state_dir, "samples.jsonl")

    @property
    def samples_lock(self) -> str:
        return os.path.join(self.state_dir, "samples.lock")

    @property
    def sampler_json(self) -> str:
        return os.path.join(self.state_dir, "sampler.json")

    @property
    def roots_json(self) -> str:
        return os.path.join(self.state_dir, "roots.json")

    @property
    def sessions_dir(self) -> str:
        return os.path.join(self.state_dir, "sessions")

    @property
    def sync_stamp(self) -> str:
        return os.path.join(self.state_dir, "sync.stamp")

    @property
    def sync_lock(self) -> str:
        return os.path.join(self.state_dir, "sync.lock")

    @property
    def local_db(self) -> str:
        return os.path.join(self.state_dir, "local.sqlite")

    @property
    def mirror_db(self) -> str:
        return os.path.join(self.state_dir, "mirror.sqlite")

    @property
    def sync_log(self) -> str:
        return os.path.join(self.state_dir, "sync.log")


def paths() -> Paths:
    """Resolve every client path from the environment (architecture section 2)."""
    home = os.path.expanduser("~")
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    claude_base = cfg if cfg else os.path.join(home, ".claude")
    return Paths(
        state_dir=(os.environ.get(STATE_DIR_ENV)
                   or os.path.join(home, ".local", "state", "claude-limits")),
        projects_dir=os.environ.get(PROJECTS_DIR_ENV) or os.path.join(claude_base, "projects"),
        claude_json=(os.environ.get(CLAUDE_JSON_ENV)
                     or (os.path.join(cfg, ".claude.json") if cfg
                         else os.path.join(home, ".claude.json"))),
        relay_config=(os.environ.get(RELAY_CONFIG_ENV)
                      or os.path.join(home, ".config", "claude-tg-relay", "config.toml")),
        cli=os.environ.get(CLI_ENV) or os.path.join(home, ".claude", "bin", "claude-limits"),
        statusline_dir=os.path.join(claude_base, "statusline"),
    )


def machine() -> str:
    """The machine id: ``CLAUDE_LIMITS_MACHINE`` or the hostname's first label."""
    name = os.environ.get(MACHINE_ENV)
    if not name:
        try:
            name = socket.gethostname().split(".")[0]
        except OSError:
            name = ""
    return re.sub(r"[^A-Za-z0-9._-]", "", name)[:64] or "unknown"


def account(path: Optional[str] = None) -> str:
    """First 12 hex digits of sha256(oauthAccount.accountUuid), or "unknown"."""
    if path is None:
        path = paths().claude_json
    try:
        with open(path, "r", encoding="utf-8") as f:
            uuid = json.load(f)["oauthAccount"]["accountUuid"]
        if not isinstance(uuid, str) or not uuid:
            return "unknown"
        return hashlib.sha256(uuid.encode()).hexdigest()[:12]
    except Exception:
        return "unknown"


# ── Small helpers ──


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def _parse_ts(value: Any) -> Optional[float]:
    """Epoch seconds of an RFC 3339 / ISO 8601 timestamp (naive = UTC), or None."""
    if not isinstance(value, str):
        return None
    m = _TS_RE.match(value)
    if m is None:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    try:
        _dt.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    t = float(calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)))
    if m.group(7):
        t += float(m.group(7))
    tz = m.group(8)
    if tz and tz != "Z":
        sign = -1 if tz[0] == "-" else 1
        digits = tz[1:].replace(":", "")
        t -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return t


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and value > 0:
        return min(value, _INT_MAX)
    return 0


def _clean_model(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9._:\-\[\]]", "", model)[:64] or "unknown"


def _clean_entrypoint(value: Any) -> str:
    if not isinstance(value, str):
        return "unknown"
    return re.sub(r"[^a-z0-9_-]", "", value.lower())[:32] or "unknown"


def project_name(cwd: Any) -> str:
    """brd D7: the basename of ``cwd``; for ``<repo>/.claude/worktrees/<name>`` the repo's."""
    if not isinstance(cwd, str) or not cwd:
        return "unknown"
    parts = [x for x in re.split(r"[\\/]+", cwd) if x]
    if not parts:
        return "unknown"
    name = parts[-1]
    for i in range(len(parts) - 3, 0, -1):
        if parts[i] == ".claude" and parts[i + 1] == "worktrees":
            name = parts[i - 1]
            break
    return name.replace("\x00", "")[:128] or "unknown"


def _variant(model: str, usage: Dict[str, Any], prompt: int) -> str:
    if usage.get("speed") == "fast":
        base = "fast"
    elif model.startswith("claude-haiku-5-5") and prompt > HAIKU_LONG_PROMPT:
        base = "long"
    else:
        base = "standard"
    return base + "-us" if usage.get("inference_geo") == "us" else base


def _usage_counts(usage: Dict[str, Any]) -> Tuple[List[int], int]:
    """The count vector (COUNT_COLS order, messages = 1) and the prompt length."""
    inp = _count(usage.get("input_tokens"))
    out = _count(usage.get("output_tokens"))
    cread = _count(usage.get("cache_read_input_tokens"))
    cc = usage.get("cache_creation")
    if not isinstance(cc, dict):
        cc = {}
    w5 = _count(cc.get("ephemeral_5m_input_tokens"))
    w1 = _count(cc.get("ephemeral_1h_input_tokens"))
    wtotal = _count(usage.get("cache_creation_input_tokens"))
    other = max(0, wtotal - w5 - w1)
    stu = usage.get("server_tool_use")
    ws = _count(stu.get("web_search_requests")) if isinstance(stu, dict) else 0
    prompt = inp + cread + max(wtotal, w5 + w1)
    return [1, inp, out, cread, w5, w1, other, ws], prompt


def _redact(text: str, token: Optional[str]) -> str:
    if token:
        text = text.replace(token, "[token]")
    return " ".join(text.split())[:300]


def _log(p: Paths, msg: str) -> None:
    """Append one line to sync.log and keep its last LOG_LINES lines."""
    try:
        os.makedirs(p.state_dir, exist_ok=True)
        with open(p.sync_log, "a", encoding="utf-8") as f:
            f.write(f"{_iso(time.time())} {' '.join(msg.split())}\n")
        with open(p.sync_log, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if len(lines) > LOG_LINES:
            tmp = f"{p.sync_log}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines[-LOG_LINES:])
            os.replace(tmp, p.sync_log)
    except OSError:
        pass


class _FileLock:
    """``fcntl.flock`` on a lock file; ``__enter__`` returns whether it was taken."""

    def __init__(self, path: str, blocking: bool = True):
        self.path = path
        self.blocking = blocking
        self.f = None

    def __enter__(self) -> bool:
        if fcntl is None:
            return True
        self.f = open(self.path, "a")
        flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(self.f, flags)
        except BlockingIOError:
            self.f.close()
            self.f = None
            return False
        return True

    def __exit__(self, *exc: Any) -> bool:
        if self.f is not None:
            self.f.close()  # closing releases the flock
            self.f = None
        return False


def sync_lock(p: Optional[Paths] = None, blocking: bool = False) -> _FileLock:
    """The ``sync.lock`` context manager; ``with sync_lock() as held:``."""
    p = p or paths()
    os.makedirs(p.state_dir, exist_ok=True)
    return _FileLock(p.sync_lock, blocking=blocking)


# ── local.sqlite (architecture section 2.2) ──

_LOCAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, dev INTEGER, ino INTEGER,"
    " size INTEGER, offset INTEGER, mtime REAL, kind TEXT, skipped INTEGER NOT NULL DEFAULT 0);"
    "CREATE TABLE IF NOT EXISTS seen(message_id TEXT PRIMARY KEY, bucket_start INTEGER NOT NULL,"
    " sig TEXT);"
    "CREATE INDEX IF NOT EXISTS seen_bucket_start ON seen(bucket_start);"
    "CREATE TABLE IF NOT EXISTS buckets(bucket_start INTEGER NOT NULL, account TEXT NOT NULL,"
    " model TEXT NOT NULL, kind TEXT NOT NULL, variant TEXT NOT NULL, project TEXT NOT NULL,"
    " entrypoint TEXT NOT NULL, "
    + ", ".join(f"{c} INTEGER NOT NULL DEFAULT 0" for c in COUNT_COLS)
    + ", version INTEGER NOT NULL DEFAULT 0, dirty INTEGER NOT NULL DEFAULT 0,"
    " PRIMARY KEY(" + ", ".join(BUCKET_KEY_COLS) + "));"
    "CREATE INDEX IF NOT EXISTS buckets_dirty ON buckets(dirty) WHERE dirty = 1;"
    "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);"
)

_KEY_WHERE = " AND ".join(f"{k} = ?" for k in BUCKET_KEY_COLS)
_BUCKET_ADD_SQL = (
    "UPDATE buckets SET " + ", ".join(f"{c} = {c} + ?" for c in COUNT_COLS)
    + ", version = version + 1, dirty = 1 WHERE " + _KEY_WHERE
)
_BUCKET_INSERT_SQL = (
    "INSERT INTO buckets(" + ", ".join(BUCKET_KEY_COLS + COUNT_COLS) + ", version, dirty)"
    " VALUES (" + ", ".join("?" * (len(BUCKET_KEY_COLS) + len(COUNT_COLS))) + ", 1, 1)"
)
_FILE_UPSERT_SQL = (
    "INSERT OR REPLACE INTO files(path, dev, ino, size, offset, mtime, kind, skipped)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def open_local(p: Optional[Paths] = None) -> sqlite3.Connection:
    """Open (creating if needed) ``local.sqlite``."""
    p = p or paths()
    os.makedirs(p.state_dir, exist_ok=True)
    conn = sqlite3.connect(p.local_db, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_LOCAL_SCHEMA)
    # A local.sqlite from an earlier dev run has no usage signature column.
    if "sig" not in {r[1] for r in conn.execute("PRAGMA table_info(seen)")}:
        conn.execute("ALTER TABLE seen ADD COLUMN sig TEXT")
        conn.commit()
    return conn


def _meta_get(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
    if row is None or row[0] is None:
        return default
    try:
        return json.loads(row[0])
    except ValueError:
        return default


def _meta_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, json.dumps(value)))


def _open_existing(path: str) -> Optional[sqlite3.Connection]:
    """A connection to an existing database (no DDL), or None."""
    if not os.path.isfile(path):
        return None
    try:
        return sqlite3.connect(path, timeout=5)
    except sqlite3.Error:
        return None


# ── Roots: more than one config dir (architecture section 2.7) ──

ROOT_REFRESH_SECONDS = 86400


def _roots_list(data: Any) -> List[Dict[str, Any]]:
    """The valid entries of a ``roots.json`` document (anything else reads as empty).

    The sampler keeps a small copy of this format (``limits_sampler._roots_list``);
    a test pins the two against each other.
    """
    out: List[Dict[str, Any]] = []
    if isinstance(data, dict) and isinstance(data.get("roots"), list):
        for r in data["roots"]:
            if (isinstance(r, dict) and isinstance(r.get("projects_dir"), str)
                    and isinstance(r.get("account_file"), str)
                    and isinstance(r.get("last_seen"), (int, float))
                    and not isinstance(r.get("last_seen"), bool)):
                out.append(r)
    return out


def read_roots(p: Optional[Paths] = None) -> List[Dict[str, Any]]:
    """The registered roots ``[{projects_dir, account_file, last_seen}]``; missing or corrupt: ``[]``."""
    p = p or paths()
    try:
        with open(p.roots_json, "r", encoding="utf-8") as f:
            return _roots_list(json.load(f))
    except (OSError, ValueError):
        return []


def _own_pair(p: Paths) -> Tuple[str, str]:
    return (os.path.abspath(p.projects_dir), os.path.abspath(p.claude_json))


def _write_roots(p: Paths, roots: List[Dict[str, Any]]) -> None:
    tmp = f"{p.roots_json}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"roots": roots}, f)
        os.replace(tmp, p.roots_json)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def register_root(now: Optional[float] = None, p: Optional[Paths] = None) -> bool:
    """Register this process's own pair, as the sampler does (section 2.7).

    A fresh read, the change and an atomic replace happen under ``samples.lock``,
    and only when the pair is missing or its ``last_seen`` is over a day old.
    Returns whether a write happened. Never raises.
    """
    p = p or paths()
    now = time.time() if now is None else float(now)
    pair = _own_pair(p)

    def current() -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        roots = read_roots(p)
        mine = next((r for r in roots
                     if (r["projects_dir"], r["account_file"]) == pair), None)
        return roots, mine

    try:
        _roots, mine = current()
        if mine is not None and now - mine["last_seen"] <= ROOT_REFRESH_SECONDS:
            return False
        os.makedirs(p.state_dir, exist_ok=True)
        with _FileLock(p.samples_lock):
            roots, mine = current()
            if mine is not None and now - mine["last_seen"] <= ROOT_REFRESH_SECONDS:
                return False
            if mine is None:
                roots.append({"projects_dir": pair[0], "account_file": pair[1],
                              "last_seen": now})
            else:
                mine["last_seen"] = now
            _write_roots(p, roots)
        return True
    except Exception:
        return False


def _expire_roots(p: Paths, now: float) -> None:
    """Drop registry entries not seen for ``RETENTION_DAYS`` (under the lock)."""
    cutoff = now - RETENTION_DAYS * 86400
    if all(r["last_seen"] >= cutoff for r in read_roots(p)):
        return
    try:
        with _FileLock(p.samples_lock):
            roots = read_roots(p)
            kept = [r for r in roots if r["last_seen"] >= cutoff]
            if len(kept) != len(roots):
                _write_roots(p, kept)
    except OSError:
        pass


def scan_roots(p: Paths, now: float) -> List[Tuple[str, str]]:
    """The roots a scan covers: ``[(projects_dir, account_file)]`` (section 2.7).

    This process's pair plus every registered, unexpired pair, deduplicated by
    ``realpath(projects_dir)``. Among duplicates the smallest ``projects_dir``
    string wins, so the choice does not depend on who started the sync.
    """
    cutoff = now - RETENTION_DAYS * 86400
    pairs = {_own_pair(p)}
    for r in read_roots(p):
        if r["last_seen"] >= cutoff:
            pairs.add((r["projects_dir"], r["account_file"]))
    best: Dict[str, Tuple[str, str]] = {}
    for pair in sorted(pairs):
        best.setdefault(os.path.realpath(pair[0]), pair)
    return sorted(best.values())


def _under(path: str, root: str) -> bool:
    return path.startswith(root.rstrip(os.sep) + os.sep)


# ── Scanner (architecture section 2.2) ──


def _discover(root: str) -> Optional[List[Tuple[str, str]]]:
    """``<root>/*/*.jsonl`` (main) and ``<root>/*/*/subagents/*.jsonl`` (subagent).

    None when the root cannot be listed (so a missing root never forgets files).
    """
    try:
        slugs = list(os.scandir(root))
    except OSError:
        return None
    found: List[Tuple[str, str]] = []
    for slug in slugs:
        if slug.name.startswith("."):
            continue
        try:
            if not slug.is_dir():
                continue
            entries = list(os.scandir(slug.path))
        except OSError:
            continue
        for e in entries:
            if e.name.startswith("."):
                continue
            try:
                if e.name.endswith(".jsonl") and e.is_file():
                    found.append((e.path, "main"))
                elif e.is_dir():
                    try:
                        subs = list(os.scandir(os.path.join(e.path, "subagents")))
                    except OSError:
                        continue
                    for s in subs:
                        if s.name.endswith(".jsonl") and not s.name.startswith(".") and s.is_file():
                            found.append((s.path, "subagent"))
            except OSError:
                continue
    found.sort()
    return found


def _scan_file(conn: sqlite3.Connection, path: str, kind: str, row: Optional[tuple],
               acct: str, oldest: float, stats: Dict[str, Any], touched: Set[tuple]) -> None:
    """Read one transcript's complete new lines and commit them (one transaction)."""
    deltas: Dict[tuple, List[int]] = {}
    new_seen: List[Tuple[str, int, str]] = []
    taken: Dict[str, str] = {}
    already: Dict[str, Optional[str]] = {}
    conflicts = 0
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        offset = 0
        if row is not None:
            offset = int(row[4] or 0)
            if (row[1], row[2]) != (st.st_dev, st.st_ino) or st.st_size < offset:
                offset = 0
                stats["restarted"] += 1
        if offset:
            f.seek(offset)
        pos = eof = offset
        tail = b""
        while True:
            chunk = f.read(_READ_CHUNK)
            if not chunk:
                break
            eof += len(chunk)
            data = tail + chunk if tail else chunk
            cut = data.rfind(b"\n")
            if cut < 0:
                tail = data
                continue
            tail = data[cut + 1:]
            pos += cut + 1
            for line in data[:cut].split(b"\n"):
                if _NEEDLE not in line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "assistant":
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                usage = msg.get("usage")
                model = msg.get("model")
                if (not isinstance(mid, str) or not mid or not isinstance(usage, dict)
                        or not isinstance(model, str) or not model or model == "<synthetic>"):
                    continue
                ts = _parse_ts(rec.get("timestamp"))
                if ts is None:
                    continue
                if ts < oldest:
                    stats["old_records"] += 1
                    continue
                counts, prompt = _usage_counts(usage)
                sig = ",".join(map(str, counts[1:]))
                if mid not in taken and mid not in already:
                    hit = conn.execute("SELECT sig FROM seen WHERE message_id = ?", (mid,)).fetchone()
                    if hit is not None:
                        already[mid] = hit[0]
                if mid in taken or mid in already:
                    # First record wins; a later record of the same id with other
                    # usage is only counted as drift (sig NULL: an unknown first one).
                    first = taken[mid] if mid in taken else already[mid]
                    if first is not None and first != sig:
                        conflicts += 1
                    continue
                taken[mid] = sig
                bucket_start = int(ts // BUCKET_SECONDS) * BUCKET_SECONDS
                rec_kind = "subagent" if kind == "subagent" or rec.get("isSidechain") is True else "main"
                key = (bucket_start, acct, _clean_model(model), rec_kind,
                       _variant(model, usage, prompt), project_name(rec.get("cwd")),
                       _clean_entrypoint(rec.get("entrypoint")))
                acc = deltas.get(key)
                if acc is None:
                    deltas[key] = counts
                else:
                    for i, v in enumerate(counts):
                        acc[i] += v
                new_seen.append((mid, bucket_start, sig))
    for key, counts in deltas.items():
        cur = conn.execute(_BUCKET_ADD_SQL, (*counts, *key))
        if cur.rowcount == 0:
            conn.execute(_BUCKET_INSERT_SQL, (*key, *counts))
        touched.add(key)
    if new_seen:
        conn.executemany(
            "INSERT OR IGNORE INTO seen(message_id, bucket_start, sig) VALUES (?, ?, ?)", new_seen)
    if conflicts:
        _meta_set(conn, "usage_conflicts", int(_meta_get(conn, "usage_conflicts", 0) or 0) + conflicts)
    conn.execute(_FILE_UPSERT_SQL, (path, st.st_dev, st.st_ino, eof, pos, st.st_mtime, kind, 0))
    conn.commit()
    stats["read"] += 1
    stats["messages"] += len(new_seen)


def _line_boundary(path: str, size: int) -> int:
    """The offset just after the last newline in the first ``size`` bytes (0 if none)."""
    with open(path, "rb") as f:
        end = size
        while end > 0:
            begin = max(0, end - _READ_CHUNK)
            f.seek(begin)
            cut = f.read(end - begin).rfind(b"\n")
            if cut >= 0:
                return begin + cut + 1
            end = begin
    return 0


def _housekeep(conn: sqlite3.Connection, p: Paths, now: float) -> None:
    _expire_roots(p, now)
    # A seen row goes only once its whole bucket is past the 45-day guard, so a
    # re-read can never count a record whose row was just dropped.
    conn.execute("DELETE FROM seen WHERE bucket_start + ? <= ?",
                 (BUCKET_SECONDS, now - RETENTION_DAYS * 86400))
    try:
        entries = list(os.scandir(p.sessions_dir))
    except OSError:
        return
    for e in entries:
        if not e.name.endswith(".json"):
            continue
        try:
            if now - e.stat().st_mtime > SESSION_STATE_MAX_AGE:
                os.unlink(e.path)
        except OSError:
            pass


def scan(now: Optional[float] = None, backfill_days: Optional[float] = None,
         verbose: bool = False, p: Optional[Paths] = None) -> Dict[str, Any]:
    """Scan new transcript lines into ``local.sqlite`` (architecture section 2.2).

    Returns a summary dict: ``files`` (discovered), ``tracked``, ``skipped_backfill``
    (rows recorded unread at first sight and not read since), ``new``, ``read``,
    ``restarted``, ``messages`` (newly counted), ``buckets`` (touched),
    ``old_records``, ``removed`` (vanished files forgotten), ``errors``,
    ``roots`` (transcript roots covered, section 2.7), ``seconds`` and ``first``
    (no earlier scan).

    Known limitation: a file truncated in place and regrown past its old offset
    before the next scan is not detected (only a shrink or a new inode restarts).
    """
    p = p or paths()
    now = time.time() if now is None else float(now)
    days = BACKFILL_DAYS if backfill_days is None else float(backfill_days)
    horizon = now - days * 86400
    oldest = now - RETENTION_DAYS * 86400
    t0 = time.monotonic()
    stats: Dict[str, Any] = {"files": 0, "new": 0, "read": 0, "restarted": 0, "messages": 0,
                             "buckets": 0, "old_records": 0, "removed": 0, "errors": 0}
    touched: Set[tuple] = set()
    conn = open_local(p)
    try:
        first = _meta_get(conn, "last_scan_at") is None
        known = {r[0]: r for r in conn.execute(
            "SELECT path, dev, ino, size, offset, kind, skipped FROM files")}
        register_root(now, p)
        roots = scan_roots(p, now)
        stats["roots"] = len(roots)
        listed: List[str] = []       # roots that were listed successfully
        present: Set[str] = set()    # every file found under them
        for projects_dir, account_file in roots:
            found = _discover(projects_dir)
            if found is None:
                continue
            listed.append(projects_dir)
            present.update(path for path, _ in found)
            acct = account(account_file)
            stats["files"] += len(found)
            skips = []
            for path, kind in found:
                row = known.get(path)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if row is None:
                    stats["new"] += 1
                    if st.st_mtime < horizon:
                        try:
                            start = _line_boundary(path, st.st_size)
                        except OSError:
                            continue
                        skips.append((path, st.st_dev, st.st_ino, st.st_size, start,
                                      st.st_mtime, kind, 1))
                        continue
                elif (row[1], row[2]) == (st.st_dev, st.st_ino) and st.st_size == row[3]:
                    continue
                try:
                    _scan_file(conn, path, kind, row, acct, oldest, stats, touched)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    stats["errors"] += 1
                    _log(p, f"error scan: {path}: {type(exc).__name__}: {exc.strerror or exc}")
            if skips:
                conn.executemany(_FILE_UPSERT_SQL, skips)
        # Forgetting (rev 3): a tracked file goes only when it lies under a root
        # listed in this scan and was not found there, or under no current root.
        # A root that cannot be listed forgets none of its files.
        gone = [path for path in known if path not in present and (
            any(_under(path, r) for r in listed)
            or not any(_under(path, r) for r, _ in roots))]
        if gone:
            conn.executemany("DELETE FROM files WHERE path = ?", [(g,) for g in gone])
            stats["removed"] = len(gone)
        _housekeep(conn, p, now)
        stats["buckets"] = len(touched)
        tracked, skipped = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(skipped), 0) FROM files").fetchone()
        stats["tracked"], stats["skipped_backfill"] = int(tracked), int(skipped)
        stats["seconds"] = round(time.monotonic() - t0, 3)
        stats["first"] = first
        _meta_set(conn, "last_scan_at", now)
        _meta_set(conn, "last_scan", stats)
        conn.commit()
    finally:
        conn.close()
    if first:
        _log(p, f"first scan (backfill {days:g} d): {format_scan(stats)}")
    elif verbose:
        _log(p, format_scan(stats))
    return stats


# ── Relay transport ──


INSECURE_URL = "insecure_relay_url"


class RelayError(Exception):
    """An HTTP or network failure talking to the relay; the text holds no token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the bearer header must not follow one to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _load_relay(p: Paths) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """``(server_url, token, None)`` or ``(None, None, problem)``."""
    path = p.relay_config
    if not os.path.isfile(path):
        return None, None, f"no relay config at {path}"
    if tomllib is None:
        return None, None, "no TOML parser (install tomli)"
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except Exception as exc:
        return None, None, f"relay config unreadable ({type(exc).__name__})"
    url = raw.get("server_url")
    token = raw.get("installation_token")
    if not isinstance(url, str) or not url.strip() or not isinstance(token, str) or not token.strip():
        return None, None, "relay config has no server_url or installation_token"
    url = url.strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, None, "relay server_url is not an http(s) URL"
    return url, token.strip(), None


def _relay_host(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host


def _insecure_url(url: str) -> bool:
    """True for plain http to a non-loopback host: the bearer must not travel there."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "http" and (parts.hostname or "").lower() not in (
        "127.0.0.1", "::1", "localhost")


def _request(method: str, url: str, token: str, body: Optional[Dict[str, Any]] = None) -> Any:
    """One relay request with the bearer token and a 10 s timeout; JSON in and out."""
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
               "User-Agent": "claude-limits/1"}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            status = resp.getcode()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", "replace")
        except Exception:
            pass
        finally:
            exc.close()
        raise RelayError(_redact(f"HTTP {exc.code}" + (f": {detail}" if detail else ""), token)) from None
    except urllib.error.URLError as exc:
        raise RelayError(_redact(f"network error: {exc.reason}", token)) from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise RelayError(_redact(f"network error: {type(exc).__name__}: {exc}", token)) from None
    if status != 200:
        raise RelayError(f"HTTP {status}")
    try:
        return json.loads(raw)
    except ValueError:
        raise RelayError("relay response is not JSON") from None


# ── Push (architecture section 2.3) ──

_HEX24 = re.compile(r"^[0-9a-f]{24}$")
_KEY12 = re.compile(r"^([0-9a-f]{12}|unknown)$")
_UTC_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_CC_VERSION = re.compile(r"^[0-9A-Za-z.+\-]{1,32}$")


def _pct(value: Any) -> Tuple[bool, Optional[float]]:
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    if value != value or not 0 <= value <= 100:
        return False, None
    return True, value


def _resets(value: Any) -> Tuple[bool, Optional[int]]:
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _INT_MAX:
        return False, None
    return True, value


def build_sample(obj: Any, now: float) -> Optional[Dict[str, Any]]:
    """The wire sample (architecture 4.1) built field by field, or None if malformed.

    Every check mirrors the relay's validation, so one bad outbox line is
    skipped here instead of failing a whole batch with a 422. An invalid
    ``cc_version`` is dropped to null rather than losing the sample.
    """
    if not isinstance(obj, dict):
        return None
    sid = obj.get("sample_id")
    observed = obj.get("observed_at")
    skey = obj.get("session_key")
    acct = obj.get("account")
    fresh = obj.get("fresh")
    changed = obj.get("changed")
    if not isinstance(sid, str) or not _HEX24.match(sid):
        return None
    if not isinstance(observed, str) or not _UTC_Z.match(observed):
        return None
    ts = _parse_ts(observed)
    if ts is None or ts > now + SAMPLE_MAX_FUTURE:
        return None
    if not isinstance(skey, str) or not _KEY12.match(skey):
        return None
    if not isinstance(acct, str) or not _KEY12.match(acct):
        return None
    if not isinstance(fresh, bool) or not isinstance(changed, bool):
        return None
    ok5, p5 = _pct(obj.get("five_hour_pct"))
    ok5r, r5 = _resets(obj.get("five_hour_resets_at"))
    ok7, p7 = _pct(obj.get("seven_day_pct"))
    ok7r, r7 = _resets(obj.get("seven_day_resets_at"))
    if not (ok5 and ok5r and ok7 and ok7r):
        return None
    ver = obj.get("cc_version")
    if not isinstance(ver, str) or not _CC_VERSION.match(ver):
        ver = None
    return {
        "sample_id": sid, "observed_at": observed, "session_key": skey, "account": acct,
        "fresh": fresh, "changed": changed,
        "five_hour_pct": p5, "five_hour_resets_at": r5,
        "seven_day_pct": p7, "seven_day_resets_at": r7,
        "cc_version": ver,
    }


def _read_outbox(conn: sqlite3.Connection, p: Paths, now: float
                 ) -> Optional[Tuple[int, int, int, List[Dict[str, Any]], int]]:
    """Up to MAX_SAMPLES_PER_BATCH complete lines from the stored offset.

    Returns ``(start, end, inode, samples, malformed)`` or None when no complete
    line is pending. A changed inode or a file shorter than the offset restarts
    at 0.
    """
    try:
        st = os.stat(p.samples)
    except OSError:
        return None
    offset = int(_meta_get(conn, "spool_offset", 0) or 0)
    if _meta_get(conn, "spool_ino") != st.st_ino or st.st_size < offset:
        offset = 0
    if st.st_size <= offset:
        return None
    lines: List[bytes] = []
    pos = offset
    limit = MAX_SAMPLES_PER_BATCH
    with open(p.samples, "rb") as f:
        f.seek(offset)
        tail = b""
        while len(lines) < limit:
            chunk = f.read(1 << 18)
            if not chunk:
                break
            parts = (tail + chunk).split(b"\n")
            tail = parts.pop()
            for line in parts:
                lines.append(line)
                pos += len(line) + 1
                if len(lines) >= limit:
                    break
    if pos == offset:
        return None
    samples: List[Dict[str, Any]] = []
    malformed = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            sample = build_sample(json.loads(line), now)
        except (ValueError, RecursionError):
            sample = None
        if sample is None:
            malformed += 1
        else:
            samples.append(sample)
    return offset, pos, st.st_ino, samples, malformed


def _maybe_truncate(conn: sqlite3.Connection, p: Paths, end: int, ino: int) -> None:
    """Truncate a fully sent outbox over 1 MiB; the check, truncate and reset hold samples.lock."""
    try:
        if os.path.getsize(p.samples) != end or end <= OUTBOX_TRUNCATE_BYTES:
            return
    except OSError:
        return
    with _FileLock(p.samples_lock):
        try:
            st = os.stat(p.samples)
        except OSError:
            return
        if st.st_ino != ino or st.st_size != end:
            return
        with open(p.samples, "r+b") as f:
            f.truncate(0)
        _meta_set(conn, "spool_offset", 0)
        conn.commit()


def _bucket_item(row: tuple) -> Dict[str, Any]:
    """A wire bucket (architecture 4.2) from a ``buckets`` row, field by field."""
    item: Dict[str, Any] = {"bucket_start": _iso(row[0])}
    for i, col in enumerate(BUCKET_KEY_COLS[1:], start=1):
        item[col] = row[i]
    for j, col in enumerate(COUNT_COLS, start=len(BUCKET_KEY_COLS)):
        item[col] = int(row[j])
    return item


def _outbox_pending(conn: sqlite3.Connection, p: Paths) -> Tuple[int, int]:
    """``(lines, bytes)`` of the outbox past the stored offset."""
    try:
        st = os.stat(p.samples)
    except OSError:
        return 0, 0
    offset = int(_meta_get(conn, "spool_offset", 0) or 0)
    if _meta_get(conn, "spool_ino") != st.st_ino or st.st_size < offset:
        offset = 0
    if st.st_size <= offset:
        return 0, 0
    lines = 0
    with open(p.samples, "rb") as f:
        f.seek(offset)
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            lines += chunk.count(b"\n")
    return lines, st.st_size - offset


def push(now: Optional[float] = None, max_batches: Optional[int] = None, verbose: bool = False,
         p: Optional[Paths] = None) -> Dict[str, Any]:
    """Send pending samples and dirty buckets to the relay (architecture section 2.3).

    Returns ``{"result": "ok"|"partial"|"no_relay"|"error", "ok": bool,
    "samples_sent", "buckets_sent", "batches", "malformed_samples", "error"}``.
    ``partial`` means the batch cap was reached with data still pending.
    """
    p = p or paths()
    now = time.time() if now is None else float(now)
    cap = MAX_BATCHES if max_batches is None else int(max_batches)
    out: Dict[str, Any] = {"result": "ok", "ok": True, "samples_sent": 0, "buckets_sent": 0,
                           "batches": 0, "malformed_samples": 0, "error": None}
    url, token, problem = _load_relay(p)
    conn = open_local(p)
    try:
        if url is None or token is None:
            out.update(result="no_relay", ok=False, error=problem)
            _meta_set(conn, "last_push_result", "no_relay")
            _meta_set(conn, "last_push_at", now)
            conn.commit()
            return out
        mach = machine()
        try:
            if _insecure_url(url):
                raise RelayError(INSECURE_URL)
            exhausted = False
            while out["batches"] < cap:
                posted = False
                chunk = _read_outbox(conn, p, now)
                if chunk is not None:
                    _start, end, ino, samples, malformed = chunk
                    if samples:
                        _request("POST", url + BATCH_PATH, token,
                                 {"schema": 1, "machine": mach, "samples": samples, "buckets": []})
                        posted = True
                    _meta_set(conn, "spool_offset", end)
                    _meta_set(conn, "spool_ino", ino)
                    if malformed:
                        _meta_set(conn, "malformed_samples",
                                  int(_meta_get(conn, "malformed_samples", 0) or 0) + malformed)
                    conn.commit()
                    out["samples_sent"] += len(samples)
                    out["malformed_samples"] += malformed
                    _maybe_truncate(conn, p, end, ino)
                rows = conn.execute(
                    "SELECT " + ", ".join(BUCKET_KEY_COLS + COUNT_COLS) + ", version FROM buckets"
                    " WHERE dirty = 1 ORDER BY bucket_start LIMIT ?",
                    (MAX_BUCKETS_PER_BATCH,)).fetchall()
                if rows:
                    _request("POST", url + BATCH_PATH, token,
                             {"schema": 1, "machine": mach, "samples": [],
                              "buckets": [_bucket_item(r) for r in rows]})
                    posted = True
                    nkey = len(BUCKET_KEY_COLS)
                    conn.executemany(
                        "UPDATE buckets SET dirty = 0 WHERE " + _KEY_WHERE + " AND version = ?",
                        [(*r[:nkey], r[-1]) for r in rows])
                    conn.commit()
                    out["buckets_sent"] += len(rows)
                if posted:
                    out["batches"] += 1
                elif chunk is None:
                    exhausted = True
                    break
            if not exhausted:
                dirty = conn.execute("SELECT COUNT(*) FROM buckets WHERE dirty = 1").fetchone()[0]
                if dirty or _outbox_pending(conn, p)[0]:
                    out["result"] = "partial"
        except RelayError as exc:
            out.update(result="error", ok=False, error=str(exc))
            _meta_set(conn, "last_error", str(exc))
            _meta_set(conn, "last_error_at", now)
            _log(p, f"error push: {exc}")
        _meta_set(conn, "last_push_result", out["result"])
        _meta_set(conn, "last_push_at", now)
        _meta_set(conn, "last_push", {k: out[k] for k in (
            "samples_sent", "buckets_sent", "batches", "malformed_samples")})
        conn.commit()
    finally:
        conn.close()
    if verbose and out["result"] != "error":
        _log(p, format_push(out))
    return out


def sync(backfill_days: Optional[float] = None, verbose: bool = False,
         now: Optional[float] = None, p: Optional[Paths] = None) -> Dict[str, Any]:
    """``sync.lock`` (non-blocking), then scan, then push.

    Returns ``{"result": "locked"}`` when another sync holds the lock;
    otherwise ``{"result", "ok", "scan", "push"}`` where ``scan`` may be
    ``{"error": ...}`` if the scan itself failed (the push still runs).
    """
    p = p or paths()
    with sync_lock(p) as held:
        if not held:
            return {"result": "locked", "ok": True}
        ok = True
        try:
            sc: Dict[str, Any] = scan(now=now, backfill_days=backfill_days, verbose=verbose, p=p)
        except Exception as exc:
            ok = False
            sc = {"error": f"{type(exc).__name__}: {exc}"}
            _log(p, f"error scan: {sc['error']}")
        pu = push(now=now, verbose=verbose, p=p)
        return {"result": pu["result"], "ok": ok and pu["ok"], "scan": sc, "push": pu}


# ── Pull and mirror (architecture section 2.4) ──

MIRROR_SAMPLE_COLS = (
    "installation_id", "installation_label", "sample_id", "machine", "account", "observed_at",
    "session_key", "fresh", "changed", "five_hour_pct", "five_hour_resets_at",
    "seven_day_pct", "seven_day_resets_at", "cc_version", "received_at", "seq",
)
MIRROR_BUCKET_COLS = (
    ("installation_id", "installation_label", "machine") + BUCKET_KEY_COLS + COUNT_COLS
    + ("updated_at", "seq")
)

_MIRROR_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS samples(installation_id INTEGER NOT NULL, installation_label TEXT,"
    " sample_id TEXT NOT NULL, machine TEXT NOT NULL, account TEXT NOT NULL,"
    " observed_at TEXT NOT NULL, session_key TEXT NOT NULL, fresh INTEGER NOT NULL,"
    " changed INTEGER NOT NULL, five_hour_pct REAL, five_hour_resets_at INTEGER,"
    " seven_day_pct REAL, seven_day_resets_at INTEGER, cc_version TEXT, received_at TEXT,"
    " seq INTEGER NOT NULL, PRIMARY KEY(installation_id, sample_id));"
    "CREATE INDEX IF NOT EXISTS samples_observed_at ON samples(observed_at);"
    "CREATE TABLE IF NOT EXISTS buckets(installation_id INTEGER NOT NULL, installation_label TEXT,"
    " machine TEXT NOT NULL, account TEXT NOT NULL, bucket_start TEXT NOT NULL,"
    " model TEXT NOT NULL, kind TEXT NOT NULL, variant TEXT NOT NULL, project TEXT NOT NULL,"
    " entrypoint TEXT NOT NULL, "
    + ", ".join(f"{c} INTEGER NOT NULL" for c in COUNT_COLS)
    + ", updated_at TEXT, seq INTEGER NOT NULL, PRIMARY KEY(installation_id, machine, "
    + ", ".join(BUCKET_KEY_COLS) + "));"
    "CREATE INDEX IF NOT EXISTS buckets_bucket_start ON buckets(bucket_start);"
    "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);"
)

_MIRROR_SAMPLE_SQL = (
    "INSERT OR REPLACE INTO samples(" + ", ".join(MIRROR_SAMPLE_COLS) + ") VALUES ("
    + ", ".join("?" * len(MIRROR_SAMPLE_COLS)) + ")"
)
_MIRROR_BUCKET_SQL = (
    "INSERT OR REPLACE INTO buckets(" + ", ".join(MIRROR_BUCKET_COLS) + ") VALUES ("
    + ", ".join("?" * len(MIRROR_BUCKET_COLS)) + ")"
)
_SAMPLE_REQUIRED = ("installation_id", "sample_id", "machine", "account", "observed_at",
                    "session_key", "fresh", "changed", "seq")
_BUCKET_REQUIRED = ("installation_id", "machine") + BUCKET_KEY_COLS + COUNT_COLS + ("seq",)


def open_mirror(path: Optional[str] = None) -> sqlite3.Connection:
    """Open (creating if needed) ``mirror.sqlite``: tables ``samples``, ``buckets``, ``meta``.

    Column names are the relay's (architecture 3.1) plus ``installation_label``;
    ``fresh``/``changed`` are 0/1 and ``bucket_start`` is RFC 3339 text.
    """
    if path is None:
        p = paths()
        os.makedirs(p.state_dir, exist_ok=True)
        path = p.mirror_db
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_MIRROR_SCHEMA)
    return conn


def mirror_upsert(conn: sqlite3.Connection, samples: List[Dict[str, Any]],
                  buckets: List[Dict[str, Any]]) -> Tuple[int, int]:
    """Upsert export rows into the mirror, replacing bucket values. The caller commits.

    Samples are keyed by ``(installation_id, sample_id)``, buckets by
    ``(installation_id, machine, <bucket key>)``. Rows are picked column by
    column; a row missing a required column is skipped. Returns the counts
    written.
    """
    ns = nb = 0
    for row in samples:
        if not isinstance(row, dict) or any(row.get(k) is None for k in _SAMPLE_REQUIRED):
            continue
        values = [row.get(c) for c in MIRROR_SAMPLE_COLS]
        values[MIRROR_SAMPLE_COLS.index("fresh")] = int(bool(row["fresh"]))
        values[MIRROR_SAMPLE_COLS.index("changed")] = int(bool(row["changed"]))
        conn.execute(_MIRROR_SAMPLE_SQL, values)
        ns += 1
    for row in buckets:
        if not isinstance(row, dict) or any(row.get(k) is None for k in _BUCKET_REQUIRED):
            continue
        conn.execute(_MIRROR_BUCKET_SQL, [row.get(c) for c in MIRROR_BUCKET_COLS])
        nb += 1
    return ns, nb


def pull(now: Optional[float] = None, limit: Optional[int] = None, verbose: bool = False,
         p: Optional[Paths] = None) -> Dict[str, Any]:
    """Page through ``/v1/usage/export`` into the mirror until ``more`` is false.

    Each page's upserts and its cursor commit together. Returns
    ``{"result": "ok"|"no_relay"|"error", "ok", "pages", "samples", "buckets",
    "cursor", "error"}``.
    """
    p = p or paths()
    now = time.time() if now is None else float(now)
    limit = EXPORT_LIMIT if limit is None else int(limit)
    out: Dict[str, Any] = {"result": "ok", "ok": True, "pages": 0, "samples": 0, "buckets": 0,
                           "cursor": 0, "error": None}
    url, token, problem = _load_relay(p)
    os.makedirs(p.state_dir, exist_ok=True)
    conn = open_mirror(p.mirror_db)
    try:
        cursor = int(_meta_get(conn, "cursor", 0) or 0)
        out["cursor"] = cursor
        if url is None or token is None:
            out.update(result="no_relay", ok=False, error=problem)
        else:
            try:
                if _insecure_url(url):
                    raise RelayError(INSECURE_URL)
                while True:
                    query = urllib.parse.urlencode({"after_seq": cursor, "limit": limit})
                    page = _request("GET", f"{url}{EXPORT_PATH}?{query}", token)
                    if not isinstance(page, dict):
                        raise RelayError("export response is not an object")
                    samples = page.get("samples")
                    buckets = page.get("buckets")
                    next_seq = page.get("next_seq")
                    more = page.get("more")
                    if (not isinstance(samples, list) or not isinstance(buckets, list)
                            or isinstance(next_seq, bool) or not isinstance(next_seq, int)
                            or not isinstance(more, bool)):
                        raise RelayError("export response is malformed")
                    ns, nb = mirror_upsert(conn, samples, buckets)
                    previous = cursor
                    if next_seq > cursor:
                        cursor = next_seq
                        _meta_set(conn, "cursor", cursor)
                    conn.commit()
                    out["pages"] += 1
                    out["samples"] += ns
                    out["buckets"] += nb
                    out["cursor"] = cursor
                    if not more:
                        break
                    if cursor == previous:
                        raise RelayError("export cursor did not advance")
            except RelayError as exc:
                conn.rollback()
                out.update(result="error", ok=False, error=str(exc))
                _meta_set(conn, "last_pull_error", str(exc))
                _meta_set(conn, "last_pull_error_at", now)
                _log(p, f"error pull: {exc}")
        _meta_set(conn, "last_pull_at", now)
        _meta_set(conn, "last_pull_result", out["result"])
        conn.commit()
    finally:
        conn.close()
    if verbose and out["result"] == "ok":
        _log(p, format_pull(out))
    return out


# ── Status (architecture section 2.6) ──


def _newest_sample_at(p: Paths) -> Optional[float]:
    """When the sampler last wrote a line: ``sampler.json``, else the outbox's last line."""
    try:
        with open(p.sampler_json, "r", encoding="utf-8") as f:
            gate = json.load(f)
        entries = gate.get("by_account_file") if isinstance(gate, dict) else None
        stamps = [e["written_at"] for e in entries.values()
                  if isinstance(e, dict) and isinstance(e.get("written_at"), (int, float))
                  and not isinstance(e.get("written_at"), bool)] if isinstance(entries, dict) else []
        if stamps:
            return float(max(stamps))
    except (OSError, ValueError):
        pass
    try:
        with open(p.samples, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            lines = [x for x in f.read().split(b"\n") if x.strip()]
        if lines:
            return _parse_ts(json.loads(lines[-1]).get("observed_at"))
    except (OSError, ValueError, AttributeError):
        pass
    return None


def status(now: Optional[float] = None, p: Optional[Paths] = None) -> Dict[str, Any]:
    """Section 2.6 as a dict. Reads only; creates nothing. Holds no token."""
    p = p or paths()
    now = time.time() if now is None else float(now)
    url, _token, problem = _load_relay(p)
    del _token
    d: Dict[str, Any] = {
        "machine": machine(),
        "account": account(p.claude_json),
        "relay": {"configured": url is not None, "host": _relay_host(url), "problem": problem},
        "state_dir": p.state_dir,
        "projects_dir": p.projects_dir,
        "files_tracked": 0,
        "files_skipped_backfill": 0,
        "last_scan_at": None,
        "last_scan_seconds": None,
        "messages_seen": 0,
        "messages_counted": 0,
        "buckets": 0,
        "dirty_buckets": 0,
        "outbox": {"lines": 0, "bytes": 0},
        "malformed_samples": 0,
        "usage_conflicts": 0,
        "last_push": {"result": None, "at": None},
        "last_error": {"message": None, "at": None},
        "mirror": {"cursor": None, "last_pull_at": None, "last_pull_result": None,
                   "last_pull_error": None},
        "newest_sample_age_seconds": None,
        "sampler_installed": any(
            os.path.isfile(os.path.join(sl, "limits_sampler.py"))
            and os.path.isfile(os.path.join(sl, "statusline.py"))
            for sl in (os.path.join(os.path.expanduser("~"), ".claude", "statusline"),
                       p.statusline_dir)),
        "roots": [],
        "roots_warning": None,
    }
    roots = scan_roots(p, now)
    d["roots"] = [{"projects_dir": pd, "account": account(af), "files_tracked": 0}
                  for pd, af in roots]
    cutoff = now - RETENTION_DAYS * 86400
    by_real: Dict[str, Set[str]] = {}
    for pd, af in {_own_pair(p)} | {(r["projects_dir"], r["account_file"])
                                    for r in read_roots(p) if r["last_seen"] >= cutoff}:
        by_real.setdefault(os.path.realpath(pd), set()).add(account(af))
    shared = sorted(k for k, v in by_real.items() if len(v) > 1)
    if shared:
        d["roots_warning"] = (
            "transcripts are shared between config dirs with different accounts"
            f" ({len(shared)} shared dir{'s' if len(shared) > 1 else ''}); the account cannot be"
            " told apart by root, so the scan uses one of them. Do not share or symlink projects/.")
    local = _open_existing(p.local_db)
    if local is not None:
        try:
            tracked, skipped = local.execute(
                "SELECT COUNT(*), COALESCE(SUM(skipped), 0) FROM files").fetchone()
            d["files_tracked"], d["files_skipped_backfill"] = int(tracked), int(skipped)
            paths_tracked = [r[0] for r in local.execute("SELECT path FROM files")]
            for entry in d["roots"]:
                entry["files_tracked"] = sum(1 for x in paths_tracked
                                             if _under(x, entry["projects_dir"]))
            d["messages_seen"] = local.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
            n, msgs, dirty = local.execute(
                "SELECT COUNT(*), COALESCE(SUM(messages), 0), COALESCE(SUM(dirty), 0)"
                " FROM buckets").fetchone()
            d["buckets"], d["messages_counted"], d["dirty_buckets"] = int(n), int(msgs), int(dirty)
            at = _meta_get(local, "last_scan_at")
            d["last_scan_at"] = _iso(at) if isinstance(at, (int, float)) else None
            last = _meta_get(local, "last_scan")
            if isinstance(last, dict):
                d["last_scan_seconds"] = last.get("seconds")
            lines, size = _outbox_pending(local, p)
            d["outbox"] = {"lines": lines, "bytes": size}
            d["malformed_samples"] = int(_meta_get(local, "malformed_samples", 0) or 0)
            d["usage_conflicts"] = int(_meta_get(local, "usage_conflicts", 0) or 0)
            at = _meta_get(local, "last_push_at")
            d["last_push"] = {"result": _meta_get(local, "last_push_result"),
                              "at": _iso(at) if isinstance(at, (int, float)) else None}
            at = _meta_get(local, "last_error_at")
            d["last_error"] = {"message": _meta_get(local, "last_error"),
                               "at": _iso(at) if isinstance(at, (int, float)) else None}
        except sqlite3.Error:
            pass
        finally:
            local.close()
    else:
        try:
            size = os.path.getsize(p.samples)
            with open(p.samples, "rb") as f:
                d["outbox"] = {"lines": f.read().count(b"\n"), "bytes": size}
        except OSError:
            pass
    mirror = _open_existing(p.mirror_db)
    if mirror is not None:
        try:
            at = _meta_get(mirror, "last_pull_at")
            d["mirror"] = {"cursor": _meta_get(mirror, "cursor", 0),
                           "last_pull_at": _iso(at) if isinstance(at, (int, float)) else None,
                           "last_pull_result": _meta_get(mirror, "last_pull_result"),
                           "last_pull_error": _meta_get(mirror, "last_pull_error")}
        except sqlite3.Error:
            pass
        finally:
            mirror.close()
    newest = _newest_sample_at(p)
    if newest is not None:
        d["newest_sample_age_seconds"] = max(0, int(now - newest))
    return d


def _age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "none"
    if seconds < 120:
        return f"{seconds} s ago"
    if seconds < 7200:
        return f"{seconds // 60} min ago"
    if seconds < 172800:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def format_status(d: Dict[str, Any]) -> str:
    """The text form of ``status()``."""
    relay = d["relay"]
    relay_txt = (f"{relay['host']}" if relay["configured"]
                 else f"not configured ({relay['problem']}); data stays queued")
    scan_txt = "never"
    if d["last_scan_at"]:
        scan_txt = d["last_scan_at"]
        if d["last_scan_seconds"] is not None:
            scan_txt += f" ({d['last_scan_seconds']:.2f} s)"
    push = d["last_push"]
    push_txt = f"{push['result']} at {push['at']}" if push["result"] else "never"
    err = d["last_error"]
    err_txt = f"{err['message']} (at {err['at']})" if err["message"] else "none"
    m = d["mirror"]
    if m["last_pull_at"]:
        mirror_txt = f"cursor {m['cursor']}, last pull {m['last_pull_at']} ({m['last_pull_result']})"
        if m["last_pull_result"] == "error" and m["last_pull_error"]:
            mirror_txt += f": {m['last_pull_error']}"
    else:
        mirror_txt = "never pulled"
    outbox = d["outbox"]
    outbox_txt = f"{outbox['lines']} lines, {outbox['bytes']} bytes pending"
    if d["malformed_samples"]:
        outbox_txt += f" ({d['malformed_samples']} malformed lines skipped so far)"
    msgs_txt = f"{d['messages_seen']} seen (last {RETENTION_DAYS} d), {d['messages_counted']} counted"
    if d.get("usage_conflicts"):
        msgs_txt += (f"; {d['usage_conflicts']} repeated records with different usage"
                     " (first one counted)")
    rows = [
        ("machine", d["machine"]),
        ("account", d["account"]),
        ("relay", relay_txt),
        ("state dir", d["state_dir"]),
    ]
    roots = d.get("roots") or [{"projects_dir": d["projects_dir"], "account": d["account"],
                                "files_tracked": d["files_tracked"]}]
    for r in roots:
        rows.append(("transcripts", f"{r['projects_dir']} (account {r['account']},"
                                    f" {r['files_tracked']} files tracked)"))
    if d.get("roots_warning"):
        rows.append(("warning", d["roots_warning"]))
    rows += [
        ("files", f"{d['files_tracked']} tracked, {d['files_skipped_backfill']} skipped as older"
                  " than the backfill"),
        ("last scan", scan_txt),
        ("messages", msgs_txt),
        ("buckets", f"{d['buckets']}, {d['dirty_buckets']} dirty"),
        ("outbox", outbox_txt),
        ("last push", push_txt),
        ("last error", err_txt),
        ("mirror", mirror_txt),
        ("newest sample", _age(d["newest_sample_age_seconds"])),
        ("sampler", "installed next to statusline.py" if d["sampler_installed"]
                    else "not installed"),
    ]
    width = max(len(k) for k, _ in rows)
    return "\n".join(f"{k.ljust(width)}  {v}" for k, v in rows)


def format_scan(s: Dict[str, Any]) -> str:
    if "error" in s:
        return f"scan: failed: {s['error']}"
    txt = (f"scan: {s['tracked']} files tracked ({s['skipped_backfill']} skipped as older than"
           f" the backfill), {s['read']} read, {s['messages']} new messages in"
           f" {s['buckets']} buckets, {s['seconds']:.2f} s")
    if s.get("roots", 1) > 1:
        txt += f", {s['roots']} transcript roots"
    if s.get("errors"):
        txt += f", {s['errors']} unreadable files (see sync.log)"
    return txt


def format_push(r: Dict[str, Any]) -> str:
    if r["result"] == "no_relay":
        return f"push: {r['error']}; data stays queued"
    sent = (f"{r['samples_sent']} samples and {r['buckets_sent']} buckets in"
            f" {r['batches']} batches")
    if r["malformed_samples"]:
        sent += f" ({r['malformed_samples']} malformed outbox lines skipped)"
    if r["result"] == "error":
        return f"push: failed after {sent}: {r['error']}; the rest stays queued"
    if r["result"] == "partial":
        return f"push: {sent}; more pending (batch cap {MAX_BATCHES})"
    return f"push: {sent}"


def format_pull(r: Dict[str, Any]) -> str:
    if r["result"] == "no_relay":
        return f"pull: {r['error']}"
    got = f"{r['pages']} pages, {r['samples']} samples, {r['buckets']} buckets; cursor {r['cursor']}"
    if r["result"] == "error":
        return f"pull: failed after {got}: {r['error']}"
    return f"pull: {got}"
