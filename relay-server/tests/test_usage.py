"""Tests for epic 55-01: usage store (schema v7), POST /v1/usage/batch and
GET /v1/usage/export. No network; FakeTelegramBackend via conftest."""

from __future__ import annotations

import copy
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from relay_server.db import SCHEMA_VERSION, connect, get_schema_version, init_schema
from relay_server.tokens import generate_token, hash_token

# ---------------------------------------------------------------------------
# Payload builders
# ---------------------------------------------------------------------------

BASE_TS = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def sample(n: int = 1, **over) -> dict:
    d = {
        "sample_id": f"{n:024x}",
        "observed_at": "2026-12-03T18:40:12Z",
        "session_key": "a1b2c3d4e5f6",
        "account": "0123456789ab",
        "fresh": True,
        "changed": False,
        "five_hour_pct": None,
        "five_hour_resets_at": None,
        "seven_day_pct": 41.3,
        "seven_day_resets_at": 1796688000,
        "cc_version": "2.1.335",
    }
    d.update(over)
    return d


def bucket(i: int = 0, **over) -> dict:
    d = {
        "bucket_start": _iso(BASE_TS + timedelta(seconds=300 * i)),
        "account": "0123456789ab",
        "model": "claude-opus-4-5",
        "kind": "main",
        "variant": "standard",
        "project": "claude-hooks",
        "entrypoint": "cli",
        "messages": 3,
        "input": 100,
        "output": 200,
        "cache_read": 300,
        "cache_write_5m": 40,
        "cache_write_1h": 50,
        "cache_write_other": 0,
        "web_searches": 0,
    }
    d.update(over)
    return d


def batch(samples=None, buckets=None, machine="h02", **over) -> dict:
    d = {"schema": 1, "machine": machine, "samples": samples or [], "buckets": buckets or []}
    d.update(over)
    return d


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _add_installation(db_path: str, label: str, user_id: int | None) -> str:
    conn = connect(db_path)
    token = generate_token()
    with conn:
        conn.execute(
            "INSERT INTO installations(label, token_hash, telegram_chat_id,"
            " bound_user_id, created_at) VALUES (?, ?, ?, ?, datetime('now'))",
            (label, hash_token(token), 42 if user_id else None, user_id),
        )
    conn.close()
    return token


async def post(client, token, body):
    return await client.post("/v1/usage/batch", json=body, headers=auth(token))


async def export(client, token, **params):
    return await client.get("/v1/usage/export", params=params, headers=auth(token))


def _count(db_path: str, table: str) -> int:
    conn = connect(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _build_v6_db(path: Path) -> None:
    """A database as v6 left it: current schema minus the usage tables."""
    conn = connect(path)
    init_schema(conn)
    with conn:
        for t in ("usage_samples", "usage_buckets", "usage_counter"):
            conn.execute(f"DROP TABLE {t}")
        conn.execute("UPDATE schema_version SET version = 6")
        conn.execute(
            "INSERT INTO installations(label, token_hash, created_at)"
            " VALUES ('keep', 'h1', datetime('now'))"
        )
    conn.close()


def _schema_objects(conn: sqlite3.Connection) -> dict:
    out = {}
    for name, typ in conn.execute(
        "SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall():
        if typ == "table":
            out[(typ, name)] = [tuple(c) for c in conn.execute(f"PRAGMA table_info({name})")]
        else:
            out[(typ, name)] = name
    return out


def test_v6_migrates_to_v7_with_rows_intact(tmp_path: Path) -> None:
    p = tmp_path / "v6.db"
    _build_v6_db(p)
    conn = connect(p)
    init_schema(conn)
    assert get_schema_version(conn) == 7 == SCHEMA_VERSION
    assert conn.execute("SELECT label FROM installations").fetchone()[0] == "keep"
    assert conn.execute("SELECT seq FROM usage_counter").fetchall()[0][0] == 0
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert {"usage_samples", "usage_buckets", "usage_counter",
            "usage_samples_seq", "usage_buckets_seq"} <= names
    # Migrated and fresh schemas are the same.
    fresh = connect(tmp_path / "fresh.db")
    init_schema(fresh)
    assert _schema_objects(fresh) == _schema_objects(conn)
    conn.close()


def test_fresh_database_is_v7_and_init_twice_is_noop(tmp_path: Path) -> None:
    conn = connect(tmp_path / "f.db")
    init_schema(conn)
    assert get_schema_version(conn) == 7
    with conn:
        conn.execute("UPDATE usage_counter SET seq = 9")
    init_schema(conn)
    assert get_schema_version(conn) == 7
    assert conn.execute("SELECT seq FROM usage_counter").fetchone()[0] == 9
    assert conn.execute("SELECT COUNT(*) FROM usage_counter").fetchone()[0] == 1
    conn.close()


# ---------------------------------------------------------------------------
# Samples
# ---------------------------------------------------------------------------


async def test_sample_accepted_and_replay_is_duplicate(app_client, seeded, db_path) -> None:
    body = batch(samples=[sample(1), sample(2)])
    r = await post(app_client, seeded["token"], body)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted_samples": 2, "duplicate_samples": 0,
                        "upserted_buckets": 0, "unchanged_buckets": 0, "seq": 2}
    r = await post(app_client, seeded["token"], body)
    assert r.json() == {"accepted_samples": 0, "duplicate_samples": 2,
                        "upserted_buckets": 0, "unchanged_buckets": 0, "seq": 2}
    assert _count(db_path, "usage_samples") == 2


async def test_sample_nullable_fields_stored(app_client, seeded, db_path) -> None:
    s = sample(1, cc_version=None, seven_day_pct=None, seven_day_resets_at=None,
               five_hour_pct=100, five_hour_resets_at=5, account="unknown",
               session_key="unknown")
    r = await post(app_client, seeded["token"], batch(samples=[s]))
    assert r.status_code == 200, r.text
    conn = connect(db_path)
    row = conn.execute("SELECT * FROM usage_samples").fetchone()
    assert row["cc_version"] is None and row["five_hour_pct"] == 100
    assert row["machine"] == "h02" and row["fresh"] == 1 and row["changed"] == 0
    conn.close()


# ---------------------------------------------------------------------------
# Buckets
# ---------------------------------------------------------------------------


async def test_bucket_insert_unchanged_changed(app_client, seeded, db_path) -> None:
    tok = seeded["token"]
    r = await post(app_client, tok, batch(buckets=[bucket(0)]))
    assert r.json()["upserted_buckets"] == 1 and r.json()["seq"] == 1
    # Identical re-post: unchanged, no new seq.
    r = await post(app_client, tok, batch(buckets=[bucket(0)]))
    assert r.json() == {"accepted_samples": 0, "duplicate_samples": 0,
                        "upserted_buckets": 0, "unchanged_buckets": 1, "seq": 1}
    # Changed values replace the row and take a new seq.
    r = await post(app_client, tok, batch(buckets=[bucket(0, output=999, messages=4)]))
    assert r.json()["upserted_buckets"] == 1 and r.json()["seq"] == 2
    conn = connect(db_path)
    rows = conn.execute("SELECT output, messages, seq FROM usage_buckets").fetchall()
    assert [tuple(x) for x in rows] == [(999, 4, 2)]
    conn.close()


@pytest.mark.parametrize(
    "col,val",
    [("bucket_start", "2026-12-03T18:05:00Z"), ("account", "ffffffffffff"),
     ("model", "claude-sonnet-4-5"), ("kind", "subagent"), ("variant", "fast"),
     ("project", "other"), ("entrypoint", "sdk")],
)
async def test_bucket_differing_in_one_key_column_is_separate_row(
    app_client, seeded, db_path, col, val
) -> None:
    tok = seeded["token"]
    await post(app_client, tok, batch(buckets=[bucket(0)]))
    r = await post(app_client, tok, batch(buckets=[bucket(0, **{col: val})]))
    assert r.json()["upserted_buckets"] == 1
    assert _count(db_path, "usage_buckets") == 2


async def test_bucket_machine_is_part_of_key(app_client, seeded, db_path) -> None:
    tok = seeded["token"]
    await post(app_client, tok, batch(buckets=[bucket(0)], machine="h02"))
    r = await post(app_client, tok, batch(buckets=[bucket(0)], machine="laptop"))
    assert r.json()["upserted_buckets"] == 1
    assert _count(db_path, "usage_buckets") == 2


async def test_seq_shared_across_samples_and_buckets(app_client, seeded) -> None:
    r = await post(app_client, seeded["token"],
                   batch(samples=[sample(1)], buckets=[bucket(0), bucket(1)]))
    assert r.json()["seq"] == 3


# ---------------------------------------------------------------------------
# Validation (422)
# ---------------------------------------------------------------------------


def _case(name, mutate):
    return pytest.param(mutate, id=name)


def _top(**kw):
    def m(b):
        b.update(kw)
    return m


def _samp(**kw):
    def m(b):
        b["samples"][0].update(kw)
    return m


def _buck(**kw):
    def m(b):
        b["buckets"][0].update(kw)
    return m


FUTURE = _iso(datetime.now(timezone.utc) + timedelta(hours=25))
NEAR_FUTURE = _iso(datetime.now(timezone.utc) + timedelta(hours=23))

BAD_BODIES = [
    # unknown fields
    _case("unknown_top_level_field", _top(extra="x")),
    _case("unknown_sample_field", _samp(content="secret")),
    _case("unknown_bucket_field", _buck(content="secret")),
    # top level
    _case("schema_2", _top(schema=2)),
    _case("schema_missing", lambda b: b.pop("schema")),
    _case("machine_bad_char", _top(machine="h 02")),
    _case("machine_slash", _top(machine="a/b")),
    _case("machine_empty", _top(machine="")),
    _case("machine_too_long", _top(machine="m" * 65)),
    # sample
    _case("sample_id_short", _samp(sample_id="abc")),
    _case("sample_id_not_hex", _samp(sample_id="z" * 24)),
    _case("observed_at_not_z", _samp(observed_at="2026-12-03T18:40:12+00:00")),
    _case("observed_at_garbage", _samp(observed_at="yesterday")),
    _case("observed_at_future_24h", _samp(observed_at=FUTURE)),
    _case("account_bad", _samp(account="XYZ")),
    _case("session_key_bad", _samp(session_key="12345")),
    _case("fresh_not_bool", _samp(fresh="yes")),
    _case("changed_int", _samp(changed=1)),
    _case("pct_over_100", _samp(seven_day_pct=100.5)),
    _case("pct_negative", _samp(five_hour_pct=-0.1)),
    _case("resets_at_float", _samp(five_hour_resets_at=1.5)),
    _case("resets_at_str", _samp(seven_day_resets_at="soon")),
    _case("cc_version_bad_char", _samp(cc_version="2.1 beta")),
    _case("cc_version_too_long", _samp(cc_version="1" * 33)),
    # bucket
    _case("bucket_start_off_grid", _buck(bucket_start="2026-12-03T18:01:00Z")),
    _case("bucket_start_seconds_off_grid", _buck(bucket_start="2026-12-03T18:00:01Z")),
    _case("bucket_start_not_z", _buck(bucket_start="2026-12-03T18:00:00+00:00")),
    _case("model_bad_char", _buck(model="a b")),
    _case("model_too_long", _buck(model="m" * 65)),
    _case("kind_bad", _buck(kind="other")),
    _case("variant_bad", _buck(variant="turbo")),
    _case("variant_bad_suffix", _buck(variant="fast-eu")),
    _case("project_slash", _buck(project="a/b")),
    _case("project_backslash", _buck(project="a\\b")),
    _case("project_nul", _buck(project="a\x00b")),
    _case("project_too_long", _buck(project="p" * 129)),
    _case("entrypoint_upper", _buck(entrypoint="CLI")),
    _case("entrypoint_too_long", _buck(entrypoint="e" * 33)),
    _case("count_negative", _buck(input=-1)),
    _case("count_float", _buck(output=1.5)),
    _case("count_missing", lambda b: b["buckets"][0].pop("web_searches")),
    _case("count_overflow", _buck(input=2**63)),
]


@pytest.mark.parametrize("mutate", BAD_BODIES)
async def test_validation_rejects_with_422_and_stores_nothing(
    app_client, seeded, db_path, mutate
) -> None:
    body = batch(samples=[sample(1)], buckets=[bucket(0)])
    mutate(body)
    r = await post(app_client, seeded["token"], body)
    assert r.status_code == 422, r.text
    assert _count(db_path, "usage_samples") == 0
    assert _count(db_path, "usage_buckets") == 0


async def test_observed_at_within_24h_ahead_accepted(app_client, seeded) -> None:
    r = await post(app_client, seeded["token"],
                   batch(samples=[sample(1, observed_at=NEAR_FUTURE)]))
    assert r.status_code == 200, r.text


async def test_too_many_samples_422(app_client, seeded) -> None:
    ok = await post(app_client, seeded["token"],
                    batch(samples=[sample(i) for i in range(2000)]))
    assert ok.status_code == 200, ok.text
    r = await post(app_client, seeded["token"],
                   batch(samples=[sample(i) for i in range(2001)]))
    assert r.status_code == 422


async def test_too_many_buckets_422(app_client, seeded) -> None:
    r = await post(app_client, seeded["token"],
                   batch(buckets=[bucket(i) for i in range(5001)]))
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


async def test_auth_required_on_both_routes(app_client, seeded) -> None:
    for tok in (None, seeded["revoked_token"], "not-a-token"):
        h = auth(tok) if tok else {}
        r = await app_client.post("/v1/usage/batch", json=batch(), headers=h)
        assert r.status_code == 401, (tok, r.text)
        r = await app_client.get("/v1/usage/export", headers=h)
        assert r.status_code == 401, (tok, r.text)


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


async def test_export_ordered_by_seq_across_tables_and_paging(app_client, seeded) -> None:
    tok = seeded["token"]
    await post(app_client, tok, batch(samples=[sample(1)]))                 # seq 1
    await post(app_client, tok, batch(buckets=[bucket(0)]))                 # seq 2
    await post(app_client, tok, batch(samples=[sample(2)]))                 # seq 3
    await post(app_client, tok, batch(buckets=[bucket(0, output=1)]))       # seq 4 (replace)
    await post(app_client, tok, batch(buckets=[bucket(1)]))                 # seq 5

    r = await export(app_client, tok)
    j = r.json()
    assert r.status_code == 200
    assert [s["seq"] for s in j["samples"]] == [1, 3]
    assert [b["seq"] for b in j["buckets"]] == [4, 5]
    assert j["next_seq"] == 5 and j["more"] is False
    row = j["samples"][0]
    assert row["installation_id"] == seeded["installation_id"]
    assert row["installation_label"] == "test"
    assert row["fresh"] is True and row["changed"] is False
    assert j["buckets"][0]["installation_label"] == "test"

    # Paging: merged order is 1,3,4,5; limit 3 stops after seq 4.
    r = await export(app_client, tok, limit=3)
    j = r.json()
    assert [s["seq"] for s in j["samples"]] == [1, 3]
    assert [b["seq"] for b in j["buckets"]] == [4]
    assert j["next_seq"] == 4 and j["more"] is True
    r = await export(app_client, tok, limit=3, after_seq=j["next_seq"])
    j = r.json()
    assert [b["seq"] for b in j["buckets"]] == [5] and j["samples"] == []
    assert j["next_seq"] == 5 and j["more"] is False
    # Nothing new: next_seq echoes after_seq.
    j = (await export(app_client, tok, after_seq=5)).json()
    assert j == {"samples": [], "buckets": [], "next_seq": 5, "more": False}


async def test_export_exact_limit_boundary_has_no_more(app_client, seeded) -> None:
    tok = seeded["token"]
    await post(app_client, tok, batch(samples=[sample(1), sample(2)]))
    j = (await export(app_client, tok, limit=2)).json()
    assert len(j["samples"]) == 2 and j["more"] is False


async def test_export_limit_capped_at_20000(app_client, seeded, db_path) -> None:
    conn = connect(db_path)
    iid = seeded["installation_id"]
    with conn:
        conn.executemany(
            "INSERT INTO usage_samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(iid, f"{i:024x}", "h02", "unknown", "2026-12-03T18:00:00Z", "unknown",
              1, 0, None, None, None, None, None, "2026-12-03T18:00:00Z", i + 1)
             for i in range(20005)],
        )
        conn.execute("UPDATE usage_counter SET seq = 20005")
    conn.close()
    j = (await export(app_client, seeded["token"], limit=999999)).json()
    assert len(j["samples"]) == 20000
    assert j["more"] is True and j["next_seq"] == 20000


async def test_export_scope_by_bound_user(app_client, seeded, db_path) -> None:
    a1 = seeded["token"]                                  # bound to user 7, label "test"
    a2 = _add_installation(db_path, "a-second", 7)        # same user
    b = _add_installation(db_path, "user-b", 8)           # other user
    solo = seeded["unbound_token"]                        # unbound

    await post(app_client, a1, batch(samples=[sample(1)], machine="a1"))
    await post(app_client, a2, batch(samples=[sample(2)], buckets=[bucket(0)], machine="a2"))
    await post(app_client, b, batch(samples=[sample(3)], buckets=[bucket(0)], machine="b"))
    await post(app_client, solo, batch(samples=[sample(4)], machine="solo"))

    def machines(j):
        return sorted({r["machine"] for r in j["samples"] + j["buckets"]})

    for tok in (a1, a2):
        j = (await export(app_client, tok)).json()
        assert machines(j) == ["a1", "a2"]
        assert {r["installation_label"] for r in j["samples"]} == {"test", "a-second"}
        assert len(j["samples"]) == 2 and len(j["buckets"]) == 1
    assert machines((await export(app_client, b)).json()) == ["b"]
    assert machines((await export(app_client, solo)).json()) == ["solo"]


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------


async def test_5000_bucket_batch_under_2s(app_client, seeded, capsys) -> None:
    body = batch(buckets=[bucket(i) for i in range(5000)])
    t0 = time.monotonic()
    r = await post(app_client, seeded["token"], body)
    dt = time.monotonic() - t0
    with capsys.disabled():
        print(f"\n[55-01] 5000-bucket batch: {dt:.3f}s")
    assert r.status_code == 200, r.text
    assert r.json()["upserted_buckets"] == 5000
    assert dt < 2.0


# ---------------------------------------------------------------------------
# 55-01 fix pass: seq allocation in the write transaction, after_seq bound,
# bool-as-number rejection
# ---------------------------------------------------------------------------


def test_write_batch_takes_write_lock_before_reading_counter(tmp_path: Path) -> None:
    from relay_server.usage import UsageBatchRequest, write_batch

    conn = connect(tmp_path / "w.db")
    init_schema(conn)
    with conn:
        conn.execute(
            "INSERT INTO installations(label, token_hash, created_at)"
            " VALUES ('x', 'h', datetime('now'))"
        )
    stmts: list[str] = []
    conn.set_trace_callback(stmts.append)
    write_batch(conn, 1, UsageBatchRequest.model_validate(batch(samples=[sample(1)])))
    conn.set_trace_callback(None)
    begin = next(i for i, s in enumerate(stmts) if s.upper().startswith("BEGIN IMMEDIATE"))
    read = next(i for i, s in enumerate(stmts) if "FROM usage_counter" in s and s.startswith("SELECT"))
    assert begin < read
    conn.close()


async def test_export_after_seq_out_of_int64_range_is_not_500(app_client, seeded) -> None:
    tok = seeded["token"]
    await post(app_client, tok, batch(samples=[sample(1)]))
    for v in (2**63, 2**70, 10**30):
        r = await export(app_client, tok, after_seq=v)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["samples"] == [] and j["buckets"] == [] and j["more"] is False


@pytest.mark.parametrize(
    "mutate",
    [
        _case("five_hour_pct_true", _samp(five_hour_pct=True)),
        _case("seven_day_pct_false", _samp(seven_day_pct=False)),
        _case("five_hour_resets_at_true", _samp(five_hour_resets_at=True)),
        _case("bucket_count_true", _buck(messages=True)),
    ],
)
async def test_booleans_rejected_for_numeric_fields(app_client, seeded, mutate) -> None:
    body = batch(samples=[sample(1)], buckets=[bucket(0)])
    mutate(body)
    r = await post(app_client, seeded["token"], body)
    assert r.status_code == 422, r.text
