"""Usage store (epic 55): request models, validation and SQL helpers.

Models use ``extra="forbid"``: an unknown field is a 422, which is how the
relay enforces the privacy allowlist (epic 55 architecture §8). All SQL here
is synchronous and is meant to run inside ``run_in_thread`` in one
transaction; ``app.py`` only wires the routes.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

MAX_SAMPLES = 2000
MAX_BUCKETS = 5000
BUCKET_GRID_SEC = 300
MAX_FUTURE = timedelta(hours=24)
EXPORT_DEFAULT_LIMIT = 5000
EXPORT_MAX_LIMIT = 20000

# Upper bound for counts and resets_at: keeps values inside sqlite's int64 so
# an absurd number is a 422 rather than an OverflowError (500).
_INT_MAX = 2**62

_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

Pct = Annotated[float, Field(ge=0, le=100)] | None
ResetsAt = Annotated[StrictInt, Field(ge=0, le=_INT_MAX)] | None
Count = Annotated[StrictInt, Field(ge=0, le=_INT_MAX)]


def _parse_utc(value: str) -> datetime:
    """Parse RFC 3339 UTC with a literal ``Z`` (whole seconds only)."""
    try:
        return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError("must be RFC 3339 UTC like 2026-12-03T18:40:12Z") from exc


class UsageSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    observed_at: str
    session_key: str = Field(pattern=r"^([0-9a-f]{12}|unknown)$")
    account: str = Field(pattern=r"^([0-9a-f]{12}|unknown)$")
    fresh: StrictBool
    changed: StrictBool
    five_hour_pct: Pct = None
    five_hour_resets_at: ResetsAt = None
    seven_day_pct: Pct = None
    seven_day_resets_at: ResetsAt = None
    cc_version: str | None = Field(default=None, pattern=r"^[0-9A-Za-z.+\-]{1,32}$")

    @field_validator("five_hour_pct", "seven_day_pct", mode="before")
    @classmethod
    def _pct_not_bool(cls, v: Any) -> Any:
        # pydantic's lax float coerces JSON true/false to 1.0/0.0.
        if isinstance(v, bool):
            raise ValueError("pct must be a number, not a boolean")
        return v

    @field_validator("observed_at")
    @classmethod
    def _observed_at_ok(cls, v: str) -> str:
        if _parse_utc(v) > datetime.now(timezone.utc) + MAX_FUTURE:
            raise ValueError("observed_at is more than 24 h in the future")
        return v


class UsageBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bucket_start: str
    account: str = Field(pattern=r"^([0-9a-f]{12}|unknown)$")
    model: str = Field(pattern=r"^[A-Za-z0-9._:\-\[\]]{0,64}$")
    kind: Literal["main", "subagent"]
    variant: str = Field(pattern=r"^(standard|fast|long)(-us)?$")
    project: str = Field(max_length=128)
    entrypoint: str = Field(pattern=r"^[a-z0-9_\-]{0,32}$")
    messages: Count
    input: Count
    output: Count
    cache_read: Count
    cache_write_5m: Count
    cache_write_1h: Count
    cache_write_other: Count
    web_searches: Count

    @field_validator("bucket_start")
    @classmethod
    def _bucket_start_on_grid(cls, v: str) -> str:
        if int(_parse_utc(v).timestamp()) % BUCKET_GRID_SEC != 0:
            raise ValueError("bucket_start must be on a 300 s boundary")
        return v

    @field_validator("project")
    @classmethod
    def _project_is_basename(cls, v: str) -> str:
        if any(ch in v for ch in ("/", "\\", "\x00")):
            raise ValueError("project must not contain '/', '\\' or NUL")
        return v


class UsageBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = Field(alias="schema")
    machine: str = Field(pattern=r"^[A-Za-z0-9._\-]{1,64}$")
    samples: list[UsageSample] = Field(default_factory=list, max_length=MAX_SAMPLES)
    buckets: list[UsageBucket] = Field(default_factory=list, max_length=MAX_BUCKETS)


_COUNT_COLS = (
    "messages",
    "input",
    "output",
    "cache_read",
    "cache_write_5m",
    "cache_write_1h",
    "cache_write_other",
    "web_searches",
)
_BUCKET_KEY_COLS = (
    "machine",
    "account",
    "bucket_start",
    "model",
    "kind",
    "variant",
    "project",
    "entrypoint",
)

_BUCKET_UPSERT_SQL = (
    "INSERT INTO usage_buckets(installation_id, "
    + ", ".join(_BUCKET_KEY_COLS + _COUNT_COLS)
    + ", updated_at, seq) VALUES ("
    + ", ".join("?" * (1 + len(_BUCKET_KEY_COLS) + len(_COUNT_COLS) + 2))
    + ") ON CONFLICT(installation_id, "
    + ", ".join(_BUCKET_KEY_COLS)
    + ") DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in _COUNT_COLS)
    + ", updated_at = excluded.updated_at, seq = excluded.seq WHERE "
    + " OR ".join(f"usage_buckets.{c} IS NOT excluded.{c}" for c in _COUNT_COLS)
)

_SAMPLE_INSERT_SQL = (
    "INSERT OR IGNORE INTO usage_samples(installation_id, sample_id, machine, account,"
    " observed_at, session_key, fresh, changed, five_hour_pct, five_hour_resets_at,"
    " seven_day_pct, seven_day_resets_at, cc_version, received_at, seq)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime(_TS_FORMAT)


def write_batch(
    conn: sqlite3.Connection, installation_id: int, req: UsageBatchRequest
) -> dict[str, int]:
    """Apply a validated batch in one transaction and return the response body."""
    now = _utcnow_iso()
    accepted = duplicate = upserted = unchanged = 0
    with conn:
        # Take the write lock before reading the counter, so a concurrent
        # writer (another process on the same file) cannot read the same value.
        conn.execute("BEGIN IMMEDIATE")
        seq = int(conn.execute("SELECT seq FROM usage_counter WHERE id = 1").fetchone()[0])
        for s in req.samples:
            cur = conn.execute(
                _SAMPLE_INSERT_SQL,
                (
                    installation_id, s.sample_id, req.machine, s.account, s.observed_at,
                    s.session_key, int(s.fresh), int(s.changed), s.five_hour_pct,
                    s.five_hour_resets_at, s.seven_day_pct, s.seven_day_resets_at,
                    s.cc_version, now, seq + 1,
                ),
            )
            if cur.rowcount == 1:
                seq += 1
                accepted += 1
            else:
                duplicate += 1
        for b in req.buckets:
            cur = conn.execute(
                _BUCKET_UPSERT_SQL,
                (
                    installation_id, req.machine, b.account, b.bucket_start, b.model,
                    b.kind, b.variant, b.project, b.entrypoint,
                    *(getattr(b, c) for c in _COUNT_COLS),
                    now, seq + 1,
                ),
            )
            if cur.rowcount == 1:
                seq += 1
                upserted += 1
            else:
                unchanged += 1
        conn.execute("UPDATE usage_counter SET seq = ? WHERE id = 1", (seq,))
    return {
        "accepted_samples": accepted,
        "duplicate_samples": duplicate,
        "upserted_buckets": upserted,
        "unchanged_buckets": unchanged,
        "seq": seq,
    }


def export_rows(
    conn: sqlite3.Connection, installation_id: int, after_seq: int, limit: int
) -> dict[str, Any]:
    """Rows with ``seq > after_seq`` for the caller's scope, ordered by seq.

    Scope: the caller's installation plus every installation sharing its
    non-null ``bound_user_id``. An unbound caller sees only its own rows.
    """
    # Clamped (like limit), so an out-of-range cursor is an empty page, not a
    # sqlite OverflowError (500).
    after_seq = min(max(0, after_seq), _INT_MAX)
    limit = min(max(1, limit), EXPORT_MAX_LIMIT)
    scope_sql = (
        "SELECT i.id FROM installations i, installations me WHERE me.id = ?"
        " AND (i.id = me.id OR (me.bound_user_id IS NOT NULL"
        " AND i.bound_user_id = me.bound_user_id))"
    )
    rows: list[tuple[int, str, dict[str, Any]]] = []
    for table, kind in (("usage_samples", "samples"), ("usage_buckets", "buckets")):
        cur = conn.execute(
            f"SELECT t.*, i.label AS installation_label FROM {table} t"
            f" JOIN installations i ON i.id = t.installation_id"
            f" WHERE t.installation_id IN ({scope_sql}) AND t.seq > ?"
            f" ORDER BY t.seq ASC LIMIT ?",
            (installation_id, after_seq, limit + 1),
        )
        for r in cur.fetchall():
            d = dict(r)
            if kind == "samples":
                d["fresh"] = bool(d["fresh"])
                d["changed"] = bool(d["changed"])
            rows.append((d["seq"], kind, d))
    rows.sort(key=lambda t: t[0])
    more = len(rows) > limit
    rows = rows[:limit]
    out: dict[str, list[dict[str, Any]]] = {"samples": [], "buckets": []}
    for _, kind, d in rows:
        out[kind].append(d)
    return {
        "samples": out["samples"],
        "buckets": out["buckets"],
        "next_seq": rows[-1][0] if rows else after_seq,
        "more": more,
    }
