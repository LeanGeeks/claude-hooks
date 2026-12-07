"""Epic 51-01: answer_seq allocation, the after_seq feed, schema v6, client.

The relay allocates ``answer_seq`` by trigger only; no test here (or any code)
assigns it by hand except the stability test that proves the unique index.
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from relay_server.app import create_app
from relay_server.client import RelayClient
from relay_server.db import SCHEMA_VERSION, connect, get_schema_version, init_schema
from relay_server.reaper import reaper_tick
from relay_server.telegram_backend import FakeTelegramBackend
from relay_server.waiters import WaiterRegistry

from tests.conftest import TEST_WEBHOOK_SECRET, _run_lifespan, make_test_config
from tests.test_answer_feed import _create_msg, _deliver_button_answer
from tests.test_relay_nudge_escalation import (
    _get_message,
    _insert_installation,
    _insert_message,
    _utcnow,
)


def _hdr(seeded: dict) -> dict:
    return {"Authorization": f"Bearer {seeded['token']}"}


async def _answer(client, seeded, mid) -> None:
    r = await _deliver_button_answer(
        client, mid, chat_id=int(seeded["chat_id"]), user_id=int(seeded["bound_user_id"])
    )
    assert r.status_code == 200


async def _poll(client, seeded, **params) -> list[dict]:
    r = await client.get("/v1/answers", headers=_hdr(seeded), params=params)
    if r.status_code == 204:
        return []
    assert r.status_code == 200, r.text
    return r.json()


# ---- the incident ----------------------------------------------------------


@pytest.mark.asyncio
async def test_late_answer_with_lower_id_is_returned_after_cursor(
    app_client, seeded, backend
) -> None:
    a = await _create_msg(app_client, seeded["token"])
    b = await _create_msg(app_client, seeded["token"])
    assert a < b
    await _answer(app_client, seeded, b)

    rows = await _poll(app_client, seeded, after_seq=0)
    assert [r["id"] for r in rows] == [b]
    cursor = max(r["answer_seq"] for r in rows)

    await _answer(app_client, seeded, a)
    rows = await _poll(app_client, seeded, after_seq=cursor)
    assert [r["id"] for r in rows] == [a]
    assert rows[0]["answer_seq"] > cursor
    # The old id cursor loses exactly this row (the bug being fixed).
    assert await _poll(app_client, seeded, after=b) == []


@pytest.mark.asyncio
async def test_both_answered_before_one_poll_is_in_answer_order(
    app_client, seeded, backend
) -> None:
    a = await _create_msg(app_client, seeded["token"])
    b = await _create_msg(app_client, seeded["token"])
    await _answer(app_client, seeded, b)
    await _answer(app_client, seeded, a)
    rows = await _poll(app_client, seeded, after_seq=0)
    assert [r["id"] for r in rows] == [b, a]
    assert rows[0]["answer_seq"] < rows[1]["answer_seq"]


@pytest.mark.asyncio
async def test_after_seq_wins_over_after(app_client, seeded, backend) -> None:
    a = await _create_msg(app_client, seeded["token"])
    b = await _create_msg(app_client, seeded["token"])
    await _answer(app_client, seeded, b)
    await _answer(app_client, seeded, a)
    rows = await _poll(app_client, seeded, after=10**9, after_seq=0)
    assert [r["id"] for r in rows] == [b, a]


@pytest.mark.asyncio
async def test_after_seq_long_poll_parks_and_wakes(app_client, seeded, backend) -> None:
    import asyncio

    a = await _create_msg(app_client, seeded["token"])

    async def _wait():
        return await app_client.get(
            "/v1/answers", headers=_hdr(seeded),
            params={"after_seq": 0, "wait": 10}, timeout=15,
        )

    task = asyncio.create_task(_wait())
    await asyncio.sleep(0.1)
    t0 = time.monotonic()
    await _answer(app_client, seeded, a)
    r = await task
    assert time.monotonic() - t0 < 3
    assert [x["id"] for x in r.json()] == [a]


# ---- group path ------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_flip_gives_each_member_a_distinct_seq(
    app_client, seeded, backend
) -> None:
    solo = await _create_msg(app_client, seeded["token"])
    await _answer(app_client, seeded, solo)
    cursor = max(r["answer_seq"] for r in await _poll(app_client, seeded, after_seq=0))

    mids = []
    for i in range(3):
        r = await app_client.post(
            "/v1/messages", headers=_hdr(seeded),
            json={
                "kind": "question", "text": f"g{i}?", "ttl_sec": 300,
                "keyboard": [[{"label": "Yes", "value": "yes"}]],
                "group_id": "seq-group-1", "group_total": 3,
            },
        )
        assert r.status_code == 200
        mids.append(r.json()["message_id"])
    for mid in mids:
        # Provisional taps: nothing is answered until the last one.
        assert await _poll(app_client, seeded, after_seq=cursor) == []
        await _answer(app_client, seeded, mid)

    rows = await _poll(app_client, seeded, after_seq=cursor)
    assert sorted(r["id"] for r in rows) == sorted(mids)
    seqs = [r["answer_seq"] for r in rows]
    assert len(set(seqs)) == 3 and all(s > cursor for s in seqs)
    assert seqs == sorted(seqs)


# ---- escalated copy --------------------------------------------------------


@pytest.mark.asyncio
async def test_escalated_copy_answer_gives_parent_highest_seq(tmp_path: Path) -> None:
    db_path = str(tmp_path / "t.db")
    conn = connect(db_path)
    init_schema(conn)
    backend = FakeTelegramBackend()
    inst_a, _ = _insert_installation(conn, chat_id=220, label="a")
    _, token_b = _insert_installation(conn, chat_id=221, label="b")
    from relay_server.tokens import hash_token

    now = _utcnow()
    parent_id = _insert_message(
        conn, inst_a, chat_id=220, tg_message_id=7001,
        escalate_at=now - timedelta(seconds=1),
        escalate_to_token_hash=hash_token(token_b),
    )
    later_id = _insert_message(conn, inst_a, chat_id=220, tg_message_id=7002)
    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    child = conn.execute(
        "SELECT * FROM messages WHERE parent_message_id = ?", (parent_id,)
    ).fetchone()
    # A higher-id row answered first.
    with conn:
        conn.execute(
            "UPDATE messages SET state='answered', answered_at=datetime('now')"
            " WHERE id = ?", (later_id,),
        )
    first_seq = conn.execute(
        "SELECT answer_seq FROM messages WHERE id = ?", (later_id,)
    ).fetchone()[0]
    assert first_seq is not None

    from tests.test_relay_nudge_escalation import _update_id_seq
    from relay_server.callback_data import encode as encode_cb

    app = create_app(backend=backend, config=make_test_config(db_path))
    async with _run_lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            uid = next(_update_id_seq)
            r = await client.post(
                f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
                json={"update_id": uid, "callback_query": {
                    "id": f"cbq-{uid}", "from": {"id": 7},
                    "data": encode_cb(int(child["id"]), 0),
                    "message": {"message_id": int(child["telegram_message_id"]),
                                "chat": {"id": 221}},
                }},
            )
            assert r.status_code == 200
    parent = _get_message(conn, parent_id)
    assert parent["state"] == "answered"
    assert parent_id < later_id
    assert parent["answer_seq"] > first_seq
    assert _get_message(conn, int(child["id"]))["answer_seq"] is None


# ---- without after_seq -----------------------------------------------------


@pytest.mark.asyncio
async def test_without_after_seq_order_and_filter_are_by_id(
    app_client, seeded, backend
) -> None:
    ids = [await _create_msg(app_client, seeded["token"]) for _ in range(3)]
    for mid in reversed(ids):
        await _answer(app_client, seeded, mid)
    rows = await _poll(app_client, seeded, after=0)
    assert [r["id"] for r in rows] == ids  # id order, not answer order
    assert all(isinstance(r["answer_seq"], int) for r in rows)
    rows = await _poll(app_client, seeded, after=ids[1])
    assert [r["id"] for r in rows] == [ids[2]]


# ---- per-id endpoint -------------------------------------------------------


@pytest.mark.asyncio
async def test_answer_response_carries_answered_at_and_seq(
    app_client, seeded, backend
) -> None:
    mid = await _create_msg(app_client, seeded["token"])
    r = await app_client.get(f"/v1/messages/{mid}/answer", headers=_hdr(seeded))
    assert r.status_code == 204  # open: no body at all
    await _answer(app_client, seeded, mid)
    r = await app_client.get(f"/v1/messages/{mid}/answer", headers=_hdr(seeded))
    body = r.json()
    assert body["state"] == "answered"
    assert body["answer_seq"] >= 1
    feed = (await _poll(app_client, seeded, after_seq=0))[0]
    assert body["answered_at"] == feed["answered_at"]
    assert body["answer_seq"] == feed["answer_seq"]


@pytest.mark.asyncio
async def test_cancelled_response_has_neither_field(app_client, seeded, backend) -> None:
    mid = await _create_msg(app_client, seeded["token"])
    r = await app_client.post(f"/v1/messages/{mid}/cancel", headers=_hdr(seeded))
    assert r.status_code == 200, r.text
    r = await app_client.get(f"/v1/messages/{mid}/answer", headers=_hdr(seeded))
    body = r.json()
    assert body["state"] == "cancelled"
    assert "answered_at" not in body and "answer_seq" not in body


# ---- schema, migration -----------------------------------------------------


def _build_v5_db(path: Path, n_answered: int = 3, bulk: bool = False) -> None:
    """Build a v5 database: a fresh v6 one with the v6 objects removed."""
    conn = connect(path)
    init_schema(conn)
    with conn:
        conn.execute("DROP TRIGGER messages_answer_seq_alloc")
        conn.execute("DROP INDEX messages_answer_seq_unique")
        conn.execute("DROP INDEX messages_answer_feed_seq")
        conn.execute("ALTER TABLE messages DROP COLUMN answer_seq")
        conn.execute("UPDATE schema_version SET version = 5")
        conn.execute(
            "INSERT INTO installations(label, token_hash, telegram_chat_id,"
            " bound_user_id, created_at) VALUES ('t','h',42,7,datetime('now'))"
        )
        if bulk:
            conn.execute(
                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n"
                " WHERE i < 10000)"
                " INSERT INTO messages(installation_id, telegram_chat_id,"
                " telegram_message_id, kind, payload_json, state, answer_json,"
                " created_at, answered_at, expires_at)"
                " SELECT 1, 42, i, 'question', '{}', 'answered', '{}',"
                " datetime('now'), datetime('2026-01-01', '+' || ((i * 7919) % 100000)"
                " || ' seconds'), datetime('now', '+1 hour') FROM n"
            )
        else:
            # id order 1,2,3 but answered_at order 3,1,2; plus an open row.
            for i, ts in enumerate(["2026-01-03", "2026-01-01", "2026-01-02"][:n_answered]):
                conn.execute(
                    "INSERT INTO messages(installation_id, telegram_chat_id,"
                    " telegram_message_id, kind, payload_json, state, answer_json,"
                    " created_at, answered_at, expires_at)"
                    " VALUES (1, 42, ?, 'question', '{}', 'answered', '{}',"
                    " datetime('now'), ?, datetime('now', '+1 hour'))",
                    (1000 + i, ts),
                )
            conn.execute(
                "INSERT INTO messages(installation_id, telegram_chat_id,"
                " telegram_message_id, kind, payload_json, state, created_at,"
                " expires_at) VALUES (1, 42, 2000, 'question', '{}', 'open',"
                " datetime('now'), datetime('now', '+1 hour'))"
            )
    conn.close()


def test_v5_backfill_breaks_answered_at_ties_by_id(tmp_path: Path) -> None:
    p = tmp_path / "v5_ties.db"
    _build_v5_db(p, n_answered=0)
    conn = connect(p)
    # Explicit ids, inserted out of id order. 30/10/20 share one answered_at;
    # 40 is earlier, 50 later. Expected order: (answered_at, id).
    # SQLite scans in rowid order and its sorter is stable on ties, so rowid
    # order alone would mask a missing `id` tiebreak. next_nudge_at is set so the
    # messages_nudge_due index (the planner's pick for state='answered') scans
    # the tied rows in descending id order, making the tiebreak load-bearing.
    with conn:
        for mid, ts in [(30, "2026-01-02"), (50, "2026-01-03"), (10, "2026-01-02"),
                        (40, "2026-01-01"), (20, "2026-01-02")]:
            conn.execute(
                "INSERT INTO messages(id, installation_id, telegram_chat_id,"
                " telegram_message_id, kind, payload_json, state, answer_json,"
                " created_at, answered_at, expires_at, next_nudge_at)"
                " VALUES (?, 1, 42, ?, 'question', '{}', 'answered', '{}',"
                " datetime('now'), ?, datetime('now', '+1 hour'),"
                " datetime('2026-01-01', '+' || (100 - ?) || ' minutes'))",
                (mid, 3000 + mid, ts, mid),
            )
    conn.close()
    conn = connect(p)
    init_schema(conn)
    rows = conn.execute(
        "SELECT id, answer_seq FROM messages WHERE state='answered' ORDER BY answer_seq"
    ).fetchall()
    assert [(r["id"], r["answer_seq"]) for r in rows] == [
        (40, 1), (10, 2), (20, 3), (30, 4), (50, 5)
    ]
    conn.close()


def test_v5_migrates_to_v6_and_backfills_in_answered_order(tmp_path: Path) -> None:
    p = tmp_path / "v5.db"
    _build_v5_db(p)
    conn = connect(p)
    init_schema(conn)
    assert get_schema_version(conn) == 7 == SCHEMA_VERSION
    rows = conn.execute(
        "SELECT id, answer_seq FROM messages ORDER BY id"
    ).fetchall()
    # ids 1,2,3 answered at Jan 3, Jan 1, Jan 2 -> seqs 3,1,2; open row NULL.
    assert [(r["id"], r["answer_seq"]) for r in rows] == [(1, 3), (2, 1), (3, 2), (4, None)]
    # Temp table cleaned up; allocation continues after the backfill.
    with conn:
        conn.execute("UPDATE messages SET state='answered' WHERE id = 4")
    assert conn.execute("SELECT answer_seq FROM messages WHERE id=4").fetchone()[0] == 4
    conn.close()


def _schema_objects(conn: sqlite3.Connection) -> dict:
    def norm(sql: str | None) -> str | None:
        return re.sub(r"\s+", " ", sql).strip() if sql else None

    out: dict = {}
    for r in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall():
        if r["type"] == "table":
            cols = [tuple(c) for c in conn.execute(f"PRAGMA table_info({r['name']})")]
            out[("table", r["name"])] = cols
        else:
            out[(r["type"], r["name"])] = norm(r["sql"])
    return out


def test_fresh_v6_and_migrated_schemas_identical(tmp_path: Path) -> None:
    fresh = connect(tmp_path / "fresh.db")
    init_schema(fresh)
    _build_v5_db(tmp_path / "v5.db")
    mig = connect(tmp_path / "v5.db")
    init_schema(mig)
    f, m = _schema_objects(fresh), _schema_objects(mig)
    assert set(f) == set(m)
    assert ("trigger", "messages_answer_seq_alloc") in f
    assert ("index", "messages_answer_seq_unique") in f
    assert ("index", "messages_answer_feed_seq") in f
    for k in f:
        assert f[k] == m[k], k


def test_backfill_10000_rows_under_5s(tmp_path: Path) -> None:
    p = tmp_path / "big.db"
    _build_v5_db(p, bulk=True)
    conn = connect(p)
    t0 = time.monotonic()
    init_schema(conn)
    assert time.monotonic() - t0 < 5.0
    seqs = [r[0] for r in conn.execute(
        "SELECT answer_seq FROM messages ORDER BY answered_at, id")]
    assert seqs == list(range(1, 10001))


def test_max_answer_seq_uses_partial_index(tmp_path: Path) -> None:
    conn = connect(tmp_path / "p.db")
    init_schema(conn)
    plan = " ".join(
        r["detail"] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT COALESCE(MAX(answer_seq), 0) + 1"
            " FROM messages WHERE answer_seq IS NOT NULL"
        )
    )
    assert "messages_answer_seq_unique" in plan, plan
    assert "SCAN messages" not in plan, plan


def test_seq_feed_query_uses_feed_seq_index(tmp_path: Path) -> None:
    conn = connect(tmp_path / "p.db")
    init_schema(conn)
    plan = " ".join(
        r["detail"] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM messages"
            " WHERE telegram_chat_id = 1 AND installation_id = 1"
            " AND state = 'answered' AND answer_seq > 0"
            " ORDER BY answer_seq ASC LIMIT 500"
        )
    )
    assert "messages_answer_feed_seq" in plan, plan


def test_unique_index_and_seq_stability(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.db")
    init_schema(conn)
    with conn:
        conn.execute(
            "INSERT INTO installations(label, token_hash, telegram_chat_id,"
            " bound_user_id, created_at) VALUES ('t','h',42,7,datetime('now'))"
        )
        for i in range(2):
            conn.execute(
                "INSERT INTO messages(installation_id, telegram_chat_id,"
                " telegram_message_id, kind, payload_json, state, created_at,"
                " expires_at) VALUES (1, 42, ?, 'question', '{}', 'open',"
                " datetime('now'), datetime('now', '+1 hour'))", (i,),
            )
        conn.execute("UPDATE messages SET state='answered' WHERE id = 2")
        conn.execute("UPDATE messages SET state='answered' WHERE id = 1")
    seqs = {r["id"]: r["answer_seq"] for r in conn.execute("SELECT id, answer_seq FROM messages")}
    assert seqs == {2: 1, 1: 2}
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute("UPDATE messages SET answer_seq = 1 WHERE id = 1")
    with conn:
        conn.execute("UPDATE messages SET render_dirty = 1 WHERE id IN (1, 2)")
        conn.execute("UPDATE messages SET state='answered' WHERE id = 1")  # no-op flip
    seqs2 = {r["id"]: r["answer_seq"] for r in conn.execute("SELECT id, answer_seq FROM messages")}
    assert seqs2 == seqs


# ---- client ----------------------------------------------------------------


def _client_capturing(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[{"id": 1, "answer_seq": 5}])

    return RelayClient(
        "http://relay.test", "tok",
        client=httpx.Client(transport=httpx.MockTransport(handler),
                            base_url="http://relay.test",
                            headers={"Authorization": "Bearer tok"}),
    )


def test_client_get_answers_default_sends_only_after_and_wait() -> None:
    seen: list = []
    rc = _client_capturing(seen)
    rc.get_answers(after=7, wait=3)
    assert dict(seen[0].url.params) == {"after": "7", "wait": "3"}
    rc.get_answers()
    assert dict(seen[1].url.params) == {"after": "0", "wait": "0"}


def test_client_get_answers_sends_after_seq_when_given_including_zero() -> None:
    seen: list = []
    rc = _client_capturing(seen)
    assert rc.get_answers(after_seq=0)[0]["answer_seq"] == 5
    assert dict(seen[0].url.params) == {"after": "0", "wait": "0", "after_seq": "0"}
