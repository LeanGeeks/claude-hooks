"""SQLite (WAL) schema management and connection helpers.

Phase 1 uses synchronous ``sqlite3`` calls wrapped in ``asyncio.to_thread``.
SQLite I/O is fast and the operations performed per request are tiny; the
threadpool keeps the code simple. If a fully-async driver is ever required,
the swap is mechanical.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

SCHEMA_VERSION = 7

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS installations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    label               TEXT NOT NULL,
    token_hash          TEXT NOT NULL UNIQUE,
    telegram_chat_id    INTEGER,
    bound_user_id       INTEGER,
    created_at          TIMESTAMP NOT NULL,
    last_seen_at        TIMESTAMP,
    revoked_at          TIMESTAMP
);

CREATE TABLE IF NOT EXISTS messages (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    installation_id      INTEGER NOT NULL REFERENCES installations(id),
    telegram_chat_id     INTEGER NOT NULL,
    telegram_message_id  INTEGER NOT NULL,
    kind                 TEXT NOT NULL,
    payload_json         TEXT NOT NULL,
    state                TEXT NOT NULL,
    answer_json          TEXT,
    created_at           TIMESTAMP NOT NULL,
    answered_at          TIMESTAMP,
    expires_at           TIMESTAMP NOT NULL,
    nudge_count          INTEGER NOT NULL DEFAULT 0,
    next_nudge_at        TIMESTAMP,
    nudge_tg_message_id  INTEGER,
    render_dirty         INTEGER NOT NULL DEFAULT 0,
    nudge_schedule_override  TEXT,
    escalate_at              TIMESTAMP,
    escalate_to_token_hash   TEXT,
    parent_message_id        INTEGER,
    answer_seq               INTEGER
);

CREATE INDEX IF NOT EXISTS messages_state_expiry
    ON messages(state, expires_at);

CREATE INDEX IF NOT EXISTS messages_nudge_due
    ON messages(state, next_nudge_at);

CREATE INDEX IF NOT EXISTS messages_render_dirty
    ON messages(render_dirty) WHERE render_dirty = 1;

CREATE INDEX IF NOT EXISTS messages_answer_feed
    ON messages(telegram_chat_id, state, id);

CREATE INDEX IF NOT EXISTS messages_escalation_due
    ON messages(state, escalate_at) WHERE escalate_at IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS messages_answer_seq_unique
    ON messages(answer_seq) WHERE answer_seq IS NOT NULL;

CREATE INDEX IF NOT EXISTS messages_answer_feed_seq
    ON messages(telegram_chat_id, installation_id, answer_seq);

CREATE TRIGGER IF NOT EXISTS messages_answer_seq_alloc
AFTER UPDATE OF state ON messages
FOR EACH ROW WHEN NEW.state = 'answered' AND NEW.answer_seq IS NULL
BEGIN
  UPDATE messages
     SET answer_seq = (SELECT COALESCE(MAX(answer_seq), 0) + 1 FROM messages
                        WHERE answer_seq IS NOT NULL)
   WHERE id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS recipients (
    telegram_chat_id  INTEGER PRIMARY KEY,
    tz                TEXT,
    windows_json      TEXT,
    nudge_enabled     INTEGER NOT NULL DEFAULT 0,
    nudge_schedule    TEXT,
    updated_at        TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS binding_codes (
    code             TEXT PRIMARY KEY,
    installation_id  INTEGER NOT NULL REFERENCES installations(id),
    created_at       TIMESTAMP NOT NULL,
    expires_at       TIMESTAMP NOT NULL,
    consumed_at      TIMESTAMP,
    bound_chat_id    INTEGER,
    bound_user_id    INTEGER
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key              TEXT NOT NULL,
    installation_id  INTEGER NOT NULL,
    request_hash     TEXT,                -- SHA-256 of canonical request body
    response_json    TEXT,                -- NULL while request is in flight
    created_at       TIMESTAMP NOT NULL,
    PRIMARY KEY (installation_id, key)
);

-- Epic 55: usage store (schema v7). seq is allocated from usage_counter.
CREATE TABLE IF NOT EXISTS usage_counter (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL);

INSERT OR IGNORE INTO usage_counter(id, seq) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS usage_samples (
  installation_id INTEGER NOT NULL REFERENCES installations(id),
  sample_id TEXT NOT NULL, machine TEXT NOT NULL, account TEXT NOT NULL,
  observed_at TEXT NOT NULL, session_key TEXT NOT NULL,
  fresh INTEGER NOT NULL, changed INTEGER NOT NULL,
  five_hour_pct REAL, five_hour_resets_at INTEGER, seven_day_pct REAL, seven_day_resets_at INTEGER,
  cc_version TEXT, received_at TEXT NOT NULL, seq INTEGER NOT NULL,
  PRIMARY KEY (installation_id, sample_id));

CREATE INDEX IF NOT EXISTS usage_samples_seq ON usage_samples(seq);

CREATE TABLE IF NOT EXISTS usage_buckets (
  installation_id INTEGER NOT NULL REFERENCES installations(id),
  machine TEXT NOT NULL, account TEXT NOT NULL, bucket_start TEXT NOT NULL,
  model TEXT NOT NULL, kind TEXT NOT NULL, variant TEXT NOT NULL,
  project TEXT NOT NULL, entrypoint TEXT NOT NULL,
  messages INTEGER NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL,
  cache_read INTEGER NOT NULL, cache_write_5m INTEGER NOT NULL, cache_write_1h INTEGER NOT NULL,
  cache_write_other INTEGER NOT NULL, web_searches INTEGER NOT NULL,
  updated_at TEXT NOT NULL, seq INTEGER NOT NULL,
  PRIMARY KEY (installation_id, machine, account, bucket_start, model, kind, variant, project, entrypoint));

CREATE INDEX IF NOT EXISTS usage_buckets_seq ON usage_buckets(seq);
"""

# Per-version migration SQL applied in ascending order when bringing an
# older database forward. Each entry is a list of statements that bring the
# schema from version (key-1) to version (key).
MIGRATIONS: dict[int, list[str]] = {
    2: [
        # v1 had no request_hash; v1 response_json was NOT NULL. Rebuild the
        # table to add the column and relax response_json nullability.
        "ALTER TABLE idempotency_keys RENAME TO idempotency_keys_v1;",
        """
        CREATE TABLE idempotency_keys (
            key              TEXT NOT NULL,
            installation_id  INTEGER NOT NULL,
            request_hash     TEXT,
            response_json    TEXT,
            created_at       TIMESTAMP NOT NULL,
            PRIMARY KEY (installation_id, key)
        );
        """,
        "INSERT INTO idempotency_keys(key, installation_id, response_json, created_at)"
        " SELECT key, installation_id, response_json, created_at FROM idempotency_keys_v1;",
        "DROP TABLE idempotency_keys_v1;",
    ],
    3: [
        # Add recipients table (availability hours, nudge config, per chat).
        """
        CREATE TABLE IF NOT EXISTS recipients (
            telegram_chat_id  INTEGER PRIMARY KEY,
            tz                TEXT,
            windows_json      TEXT,
            nudge_enabled     INTEGER NOT NULL DEFAULT 0,
            nudge_schedule    TEXT,
            updated_at        TIMESTAMP NOT NULL
        );
        """,
        # Add nudge-ladder columns to messages.
        "ALTER TABLE messages ADD COLUMN nudge_count INTEGER NOT NULL DEFAULT 0;",
        "ALTER TABLE messages ADD COLUMN next_nudge_at TIMESTAMP;",
        "ALTER TABLE messages ADD COLUMN nudge_tg_message_id INTEGER;",
        # Add render-dirty flag (owned by 19-04; defined here for one migration).
        "ALTER TABLE messages ADD COLUMN render_dirty INTEGER NOT NULL DEFAULT 0;",
        # Indexes for the new columns.
        "CREATE INDEX IF NOT EXISTS messages_nudge_due"
        " ON messages(state, next_nudge_at);",
        "CREATE INDEX IF NOT EXISTS messages_render_dirty"
        " ON messages(render_dirty) WHERE render_dirty = 1;",
    ],
    4: [
        # Add answer-feed index: installation-scoped scan by answered id.
        # Query: telegram_chat_id=X AND state='answered' AND id>N (+ installation_id filter).
        "CREATE INDEX IF NOT EXISTS messages_answer_feed"
        " ON messages(telegram_chat_id, state, id);",
    ],
    5: [
        # Three per-message reminder-policy columns (architecture §2.2).
        # All NULL for every existing row — absent means "behave exactly as
        # today" (invariant 9).  ALTER TABLE ADD COLUMN in SQLite never rebuilds
        # the table; it only appends the column definition to the schema.
        "ALTER TABLE messages ADD COLUMN nudge_schedule_override TEXT;",
        "ALTER TABLE messages ADD COLUMN escalate_at TIMESTAMP;",
        "ALTER TABLE messages ADD COLUMN escalate_to_token_hash TEXT;",
        # Parent linkage for escalated copies: a child row carries the
        # original message's id so answers are attributed correctly (§3).
        "ALTER TABLE messages ADD COLUMN parent_message_id INTEGER;",
        # Partial index for the escalation pass: only open rows with a
        # non-null escalate_at are ever scanned.
        "CREATE INDEX IF NOT EXISTS messages_escalation_due"
        " ON messages(state, escalate_at) WHERE escalate_at IS NOT NULL;",
    ],
    6: [
        # Answer sequence (epic 51 D1): a monotonic, gap-tolerant number given
        # to a message at the moment its state flips to 'answered', so the
        # answer feed can be cursored by answer order instead of id order.
        # Allocated only by the trigger below; no Python code assigns it.
        "ALTER TABLE messages ADD COLUMN answer_seq INTEGER;",
        "CREATE UNIQUE INDEX IF NOT EXISTS messages_answer_seq_unique"
        " ON messages(answer_seq) WHERE answer_seq IS NOT NULL;",
        "CREATE INDEX IF NOT EXISTS messages_answer_feed_seq"
        " ON messages(telegram_chat_id, installation_id, answer_seq);",
        # Backfill existing answered rows in (answered_at, id) order. A temp
        # table keyed by id keeps this linear (a correlated subquery over a
        # derived table would be O(n^2)). Created before the trigger exists,
        # so the UPDATE below cannot fire it.
        "CREATE TEMP TABLE _answer_seq_backfill (id INTEGER PRIMARY KEY, seq INTEGER NOT NULL);",
        "INSERT INTO _answer_seq_backfill(id, seq)"
        " SELECT id, ROW_NUMBER() OVER (ORDER BY answered_at, id)"
        " FROM messages WHERE state = 'answered';",
        "UPDATE messages SET answer_seq ="
        " (SELECT seq FROM _answer_seq_backfill b WHERE b.id = messages.id)"
        " WHERE state = 'answered';",
        "DROP TABLE _answer_seq_backfill;",
        """
        CREATE TRIGGER IF NOT EXISTS messages_answer_seq_alloc
        AFTER UPDATE OF state ON messages
        FOR EACH ROW WHEN NEW.state = 'answered' AND NEW.answer_seq IS NULL
        BEGIN
          UPDATE messages
             SET answer_seq = (SELECT COALESCE(MAX(answer_seq), 0) + 1 FROM messages
                                WHERE answer_seq IS NOT NULL)
           WHERE id = NEW.id;
        END;
        """,
    ],
    7: [
        'CREATE TABLE IF NOT EXISTS usage_counter (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL)',
        'INSERT OR IGNORE INTO usage_counter(id, seq) VALUES (1, 0)',
        'CREATE TABLE IF NOT EXISTS usage_samples (\n  installation_id INTEGER NOT NULL REFERENCES installations(id),\n  sample_id TEXT NOT NULL, machine TEXT NOT NULL, account TEXT NOT NULL,\n  observed_at TEXT NOT NULL, session_key TEXT NOT NULL,\n  fresh INTEGER NOT NULL, changed INTEGER NOT NULL,\n  five_hour_pct REAL, five_hour_resets_at INTEGER, seven_day_pct REAL, seven_day_resets_at INTEGER,\n  cc_version TEXT, received_at TEXT NOT NULL, seq INTEGER NOT NULL,\n  PRIMARY KEY (installation_id, sample_id))',
        'CREATE INDEX IF NOT EXISTS usage_samples_seq ON usage_samples(seq)',
        'CREATE TABLE IF NOT EXISTS usage_buckets (\n  installation_id INTEGER NOT NULL REFERENCES installations(id),\n  machine TEXT NOT NULL, account TEXT NOT NULL, bucket_start TEXT NOT NULL,\n  model TEXT NOT NULL, kind TEXT NOT NULL, variant TEXT NOT NULL,\n  project TEXT NOT NULL, entrypoint TEXT NOT NULL,\n  messages INTEGER NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL,\n  cache_read INTEGER NOT NULL, cache_write_5m INTEGER NOT NULL, cache_write_1h INTEGER NOT NULL,\n  cache_write_other INTEGER NOT NULL, web_searches INTEGER NOT NULL,\n  updated_at TEXT NOT NULL, seq INTEGER NOT NULL,\n  PRIMARY KEY (installation_id, machine, account, bucket_start, model, kind, variant, project, entrypoint))',
        'CREATE INDEX IF NOT EXISTS usage_buckets_seq ON usage_buckets(seq)',
    ],
}

T = TypeVar("T")


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a sqlite connection with WAL + sensible pragmas."""
    path = Path(db_path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
    _configure(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables if absent, run any pending migrations, and stamp version."""
    # Look up the version before applying CREATE-IF-NOT-EXISTS so a v1 database
    # (which already has idempotency_keys without request_hash) is correctly
    # detected and routed through the migration path.
    pre_existing = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    current = 0
    if pre_existing is not None:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is not None:
            current = int(row["version"])

    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"Unsupported schema version: {current} (expected <= {SCHEMA_VERSION})"
        )

    if current == 0:
        # Fresh database — install latest schema directly.
        with conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT INTO schema_version(version) VALUES (?)",
                (SCHEMA_VERSION,),
            )
        return

    if current == SCHEMA_VERSION:
        # Already at latest; re-apply CREATE-IF-NOT-EXISTS to catch any tables
        # that were dropped manually (defensive no-op in normal operation).
        with conn:
            conn.executescript(SCHEMA_SQL)
        return

    # Apply migrations sequentially.
    for target in range(current + 1, SCHEMA_VERSION + 1):
        stmts = MIGRATIONS.get(target)
        if stmts is None:
            raise RuntimeError(
                f"Missing migration for schema version {target}; "
                f"cannot upgrade from {current} to {SCHEMA_VERSION}"
            )
        with conn:
            for stmt in stmts:
                conn.execute(stmt)
            conn.execute("UPDATE schema_version SET version = ?", (target,))


def get_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return int(row["version"]) if row else 0


# Serialises access to the shared sqlite connection. ``sqlite3.Connection``
# objects opened with ``check_same_thread=False`` can be used from multiple
# threads, but only one operation may be in flight on the connection at a time
# — concurrent calls can otherwise raise ``sqlite3.InterfaceError: bad
# parameter or other API misuse`` or, worse, interleave a multi-statement
# transaction with reads/writes from another thread. Because every DB call in
# this module funnels through ``run_in_thread``, taking this lock here gives
# us a single chokepoint where the connection is guaranteed to be used by at
# most one thread, and lets handlers compose ``BEGIN IMMEDIATE`` / SELECT /
# UPDATE / COMMIT sequences without worrying about cross-thread interference.
_conn_lock = threading.Lock()


def _run_locked(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    with _conn_lock:
        return fn(*args, **kwargs)


async def run_in_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking sqlite callable in the default threadpool.

    Serialises callers via ``_conn_lock`` so that the shared ``sqlite3``
    connection is only ever touched by one worker thread at a time.
    """
    return await asyncio.to_thread(_run_locked, fn, *args, **kwargs)


# ---------------------------------------------------------------------------
# Recipient helpers (availability / nudge config, per chat)
# ---------------------------------------------------------------------------


class RecipientRow:
    """Parsed recipient row with defaults applied.

    Absence of a row in the ``recipients`` table is a valid, meaningful state
    ("unconfigured"): always available, nudges off.  An absent ``recipients``
    row is equivalent to a row with all defaults.
    """

    __slots__ = ("telegram_chat_id", "tz", "windows_json", "nudge_enabled", "nudge_schedule")

    def __init__(
        self,
        telegram_chat_id: int,
        tz: str | None,
        windows_json: str | None,
        nudge_enabled: bool,
        nudge_schedule: str | None,
    ) -> None:
        self.telegram_chat_id = telegram_chat_id
        self.tz = tz
        self.windows_json = windows_json
        self.nudge_enabled = nudge_enabled
        self.nudge_schedule = nudge_schedule


def load_recipient(conn: sqlite3.Connection, chat_id: int) -> RecipientRow:
    """Return the recipient record for *chat_id*, or a default row if absent.

    Always returns a ``RecipientRow``; the caller never needs to handle
    ``None``.  An absent row is indistinguishable from an explicitly
    unconfigured one: tz ``None``, windows ``None`` (always available),
    nudges off.
    """
    row = conn.execute(
        "SELECT telegram_chat_id, tz, windows_json, nudge_enabled, nudge_schedule"
        " FROM recipients WHERE telegram_chat_id = ?",
        (chat_id,),
    ).fetchone()
    if row is None:
        return RecipientRow(
            telegram_chat_id=chat_id,
            tz=None,
            windows_json=None,
            nudge_enabled=False,
            nudge_schedule=None,
        )
    return RecipientRow(
        telegram_chat_id=int(row["telegram_chat_id"]),
        tz=row["tz"],
        windows_json=row["windows_json"],
        nudge_enabled=bool(row["nudge_enabled"]),
        nudge_schedule=row["nudge_schedule"],
    )
