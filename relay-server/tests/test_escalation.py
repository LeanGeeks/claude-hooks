"""Tests for 57-01: the escalation banner (brd D4) and the answer marker (D5).

Coverage per the task's Tests section:
- The child's sent text starts with the banner and keeps the rendered body
  after it; the parent's renders and any nudge text never contain it
- The duration renders humanized from the payload's ``escalate_after_sec``
  (``24h``/``48h``, never the raw seconds)
- The retried-send path (existing child, ``tg_msg_id = 0``) carries the banner
- A button tap and a typed reply on a child record the parent's
  ``answer_json`` with ``escalated: true`` and the feed row carries it; a
  direct answer on the parent does not
- ``cancel_escalated_children``'s losing-copy edit keeps the banner (56 "not
  changed")
- D8 pin: a message that never escalates renders byte-identically

Uses FakeTelegramBackend, no network, no real bot.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from relay_server.app import create_app
from relay_server.callback_data import encode as encode_cb
from relay_server.config import RelayConfig
from relay_server.db import connect, init_schema
from relay_server.reaper import (
    cancel_escalated_children,
    escalation_banner,
    humanize_duration,
    reaper_tick,
)
from relay_server.render import render_body
from relay_server.telegram_backend import FakeTelegramBackend
from relay_server.tokens import generate_token, hash_token
from relay_server.waiters import WaiterRegistry

from tests.conftest import (  # type: ignore[attr-defined]
    TEST_WEBHOOK_SECRET,
    _run_lifespan,
    make_test_config,
)

UTC = timezone.utc
_update_id_seq = itertools.count(70000)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _banner(duration: str) -> str:
    """The D4 banner exactly as the relay must render it (wording pin)."""
    return (
        f"⏳ No answer in {duration} — this is an escalated copy."
        " The original is still live in its own chat; the first answer"
        " wins, and you can decide instead."
    )


BANNER_24H = _banner("24h")


def _esc_payload(**overrides: object) -> dict:
    """A parent payload configured to escalate after 24 h."""
    payload = {
        "kind": "question",
        "text": "Should we ship it?",
        "keyboard": [[{"label": "Yes", "value": "yes"}]],
        "escalate_after_sec": 86400,
    }
    payload.update(overrides)
    return payload


def _setup_db(tmp_path: Path) -> sqlite3.Connection:
    conn = connect(str(tmp_path / "test.db"))
    init_schema(conn)
    return conn


def _insert_installation(
    conn: sqlite3.Connection, *, chat_id: int, label: str = "inst"
) -> tuple[int, str]:
    """Return (installation_id, raw_token) for a bound installation."""
    token = generate_token()
    with conn:
        cur = conn.execute(
            "INSERT INTO installations(label, token_hash, telegram_chat_id,"
            " bound_user_id, created_at)"
            " VALUES (?, ?, ?, 7, datetime('now'))",
            (label, hash_token(token), chat_id),
        )
    return int(cur.lastrowid), token


def _insert_message(
    conn: sqlite3.Connection,
    installation_id: int,
    *,
    state: str = "open",
    chat_id: int,
    tg_message_id: int,
    payload: dict,
    expires_at: datetime | None = None,
    next_nudge_at: datetime | None = None,
    escalate_at: datetime | None = None,
    escalate_to_token_hash: str | None = None,
    parent_message_id: int | None = None,
) -> int:
    if expires_at is None:
        expires_at = datetime(9999, 12, 31, tzinfo=UTC)
    with conn:
        cur = conn.execute(
            "INSERT INTO messages("
            "installation_id, telegram_chat_id, telegram_message_id,"
            " kind, payload_json, state, created_at, expires_at,"
            " nudge_count, next_nudge_at,"
            " escalate_at, escalate_to_token_hash, parent_message_id)"
            " VALUES (?, ?, ?, 'question', ?, ?, datetime('now'), ?, 0, ?,"
            " ?, ?, ?)",
            (
                installation_id,
                chat_id,
                tg_message_id,
                json.dumps(payload),
                state,
                _iso(expires_at),
                _iso(next_nudge_at) if next_nudge_at is not None else None,
                _iso(escalate_at) if escalate_at is not None else None,
                escalate_to_token_hash,
                parent_message_id,
            ),
        )
    return int(cur.lastrowid)


def _enable_nudge(
    conn: sqlite3.Connection, chat_id: int, schedule: str = "15m"
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO recipients(telegram_chat_id, nudge_enabled, nudge_schedule,"
            " updated_at)"
            " VALUES (?, 1, ?, datetime('now'))"
            " ON CONFLICT(telegram_chat_id) DO UPDATE SET"
            " nudge_enabled=1, nudge_schedule=?, updated_at=datetime('now')",
            (chat_id, schedule, schedule),
        )


def _get_message(conn: sqlite3.Connection, message_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM messages WHERE id = ?", (message_id,)
    ).fetchone()


def _escalation_setup(
    tmp_path: Path, name: str, *, parent_chat: int, child_chat: int
):
    """Seed a due-to-escalate parent and its bound escalation target.

    Returns ``(conn, backend, parent_id, parent_tg_id, token_a)``.
    """
    conn = connect(str(tmp_path / name))
    init_schema(conn)
    backend = FakeTelegramBackend()
    inst_a, token_a = _insert_installation(conn, chat_id=parent_chat, label="a")
    _, token_b = _insert_installation(conn, chat_id=child_chat, label="b")

    now = _utcnow()
    parent_tg_id = parent_chat * 10
    parent_id = _insert_message(
        conn, inst_a, chat_id=parent_chat, tg_message_id=parent_tg_id,
        payload=_esc_payload(),
        escalate_at=now - timedelta(seconds=1),
        escalate_to_token_hash=hash_token(token_b),
    )
    return conn, backend, parent_id, parent_tg_id, token_a


async def _escalated_child(
    conn: sqlite3.Connection, backend: FakeTelegramBackend, parent_id: int
) -> tuple[int, int]:
    """Run one tick that escalates *parent_id*; return (child_id, child_tg_id)."""
    await reaper_tick(conn, backend, WaiterRegistry(), now=_utcnow())
    child = conn.execute(
        "SELECT * FROM messages WHERE parent_message_id = ?", (parent_id,)
    ).fetchone()
    assert child is not None
    return int(child["id"]), int(child["telegram_message_id"])


async def _post_webhook(client: httpx.AsyncClient, update: dict) -> httpx.Response:
    return await client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}", json=update
    )


async def _fetch_feed(
    client: httpx.AsyncClient, token: str
) -> list[dict]:
    r = await client.get(
        "/v1/answers",
        headers={"Authorization": f"Bearer {token}"},
        params={"after": 0},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ===========================================================================
# 1. The humanize helper and the banner wording (brd D4)
# ===========================================================================

class TestHumanizeDuration:
    def test_whole_hours(self) -> None:
        assert humanize_duration(3600) == "1h"
        assert humanize_duration(86400) == "24h"
        assert humanize_duration(172800) == "48h"
        assert humanize_duration(90000) == "25h"

    def test_minutes_and_seconds(self) -> None:
        assert humanize_duration(1800) == "30m"
        assert humanize_duration(5400) == "90m"
        assert humanize_duration(45) == "45s"

    def test_hours_win_over_days(self) -> None:
        # 86400 must read 24h, never 1d — the wording example is pinned.
        assert "24h" == humanize_duration(86400)


class TestEscalationBanner:
    def test_wording_pinned_24h(self) -> None:
        assert escalation_banner({"escalate_after_sec": 86400}) == BANNER_24H

    def test_wording_pinned_48h(self) -> None:
        assert escalation_banner({"escalate_after_sec": 172800}) == _banner("48h")

    def test_never_raw_seconds(self) -> None:
        banner = escalation_banner({"escalate_after_sec": 86400})
        assert "86400" not in banner
        assert "172800" not in escalation_banner({"escalate_after_sec": 172800})

    def test_missing_duration_still_names_the_copy(self) -> None:
        """A corrupt row without the field degrades; it never invents a number."""
        banner = escalation_banner({})
        assert "escalated copy" in banner
        assert "No answer in time" in banner
        assert "24h" not in banner

    def test_garbage_duration_still_names_the_copy(self) -> None:
        banner = escalation_banner({"escalate_after_sec": "tomorrow"})
        assert "No answer in time" in banner


# ===========================================================================
# 2. The escalation send carries the banner; parent and nudge never do
# ===========================================================================


@pytest.mark.asyncio
async def test_child_text_starts_with_banner_and_keeps_body(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    inst_a, _ = _insert_installation(conn, chat_id=800, label="a")
    _, token_b = _insert_installation(conn, chat_id=801, label="b")

    now = _utcnow()
    payload = _esc_payload()
    _insert_message(
        conn, inst_a, chat_id=800, tg_message_id=8001,
        payload=payload,
        escalate_at=now - timedelta(seconds=1),
        escalate_to_token_hash=hash_token(token_b),
    )

    await reaper_tick(conn, backend, WaiterRegistry(), now=now)

    assert len(backend.sent) == 1
    sent = backend.sent[0]
    assert sent.text.startswith(BANNER_24H + "\n\n")
    # The rendered body follows the banner byte for byte (tag included: the
    # copy is as open and as answerable as the parent was).
    assert sent.text[len(BANNER_24H) + 2:] == render_body(payload, "open")
    # The copy keeps the parent's keyboard so taps route to the child row.
    assert sent.keyboard == payload["keyboard"]

    # The banner is never persisted into the child's stored payload — it is
    # derived at send time, so no re-render can double it.
    child = conn.execute(
        "SELECT * FROM messages WHERE parent_message_id IS NOT NULL"
    ).fetchone()
    assert child is not None
    assert "escalated copy" not in json.loads(child["payload_json"])["text"]


@pytest.mark.asyncio
async def test_parent_renders_and_nudge_never_carry_banner(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    inst_a, _ = _insert_installation(conn, chat_id=810, label="a")
    _, token_b = _insert_installation(conn, chat_id=811, label="b")
    _enable_nudge(conn, 810, "15m")
    cfg = RelayConfig(
        db_path=str(tmp_path / "test.db"),
        webhook_secret=TEST_WEBHOOK_SECRET,
        set_webhook_on_startup=False,
    )

    now = _utcnow()
    payload = _esc_payload()
    parent_tg = 8010
    parent_id = _insert_message(
        conn, inst_a, chat_id=810, tg_message_id=parent_tg,
        payload=payload,
        next_nudge_at=now - timedelta(seconds=1),
        escalate_at=now - timedelta(seconds=1),
        escalate_to_token_hash=hash_token(token_b),
    )

    # One tick: the nudge pass and the escalation pass both fire.
    await reaper_tick(conn, backend, WaiterRegistry(), cfg, now=now)

    assert len(backend.sent) == 1
    assert backend.sent[0].text.startswith(BANNER_24H)
    # The nudge quotes the parent and never carries the banner.
    assert len(backend.replies) == 1
    assert BANNER_24H not in backend.replies[0].text
    assert backend.replies[0].text.startswith("⏳ still waiting")

    # Expire the parent: its re-render must be banner-free too.
    with conn:
        conn.execute(
            "UPDATE messages SET expires_at = ? WHERE id = ?",
            (_iso(now + timedelta(hours=1)), parent_id),
        )
    await reaper_tick(
        conn, backend, WaiterRegistry(), cfg, now=now + timedelta(hours=2)
    )
    parent_edits = [
        c for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == parent_tg
    ]
    assert parent_edits, "the parent's expiry edit is missing"
    for call in parent_edits:
        assert BANNER_24H not in (call.kwargs.get("text") or "")
    assert parent_edits[-1].kwargs["text"] == render_body(payload, "expired")

    # The parent row was never banner-ized in storage.
    assert "escalated copy" not in json.loads(_get_message(conn, parent_id)["payload_json"])["text"]


# ===========================================================================
# 3. The retried-send path (existing child, tg_msg_id = 0) carries the banner
# ===========================================================================


@pytest.mark.asyncio
async def test_retried_child_send_carries_banner(tmp_path: Path) -> None:
    attempt = {"n": 0}

    class FirstFailBackend(FakeTelegramBackend):
        async def send_message(self, **kwargs):  # type: ignore[override]
            if attempt["n"] == 0:
                attempt["n"] += 1
                raise RuntimeError("first attempt fails")
            return await super().send_message(**kwargs)

    conn = _setup_db(tmp_path)
    backend = FirstFailBackend()
    inst_a, _ = _insert_installation(conn, chat_id=820, label="a")
    _, token_b = _insert_installation(conn, chat_id=821, label="b")

    now = _utcnow()
    parent_id = _insert_message(
        conn, inst_a, chat_id=820, tg_message_id=8201,
        payload=_esc_payload(),
        escalate_at=now - timedelta(seconds=1),
        escalate_to_token_hash=hash_token(token_b),
    )

    # First tick — send fails; a child row with tg_msg_id=0 is left behind.
    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    assert len(backend.sent) == 0
    child = conn.execute(
        "SELECT * FROM messages WHERE parent_message_id = ?", (parent_id,)
    ).fetchone()
    assert child is not None
    assert int(child["telegram_message_id"]) == 0

    # Second tick — the existing child is reused and the send succeeds, and
    # the rebuilt text carries the banner again.
    await reaper_tick(
        conn, backend, WaiterRegistry(), now=now + timedelta(seconds=31)
    )
    assert len(backend.sent) == 1
    assert backend.sent[0].text.startswith(BANNER_24H + "\n\n")


# ===========================================================================
# 4. Answers on a copy carry the escalated marker; answers on the row don't
# ===========================================================================


@pytest.mark.asyncio
async def test_button_tap_on_child_marks_parent_answer_and_feed(
    tmp_path: Path,
) -> None:
    conn, backend, parent_id, _parent_tg, token_a = _escalation_setup(
        tmp_path, "tap.db", parent_chat=840, child_chat=841
    )
    child_id, child_tg_id = await _escalated_child(conn, backend, parent_id)

    cfg = make_test_config(str(tmp_path / "tap.db"))
    app = create_app(backend=backend, config=cfg)
    async with _run_lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r = await _post_webhook(
                client,
                {
                    "update_id": next(_update_id_seq),
                    "callback_query": {
                        "id": f"cbq-{next(_update_id_seq)}",
                        "from": {"id": 7},
                        "data": encode_cb(child_id, 0),
                        "message": {
                            "message_id": child_tg_id,
                            "chat": {"id": 841},
                        },
                    },
                },
            )
            assert r.status_code == 200

            feed = await _fetch_feed(client, token_a)

    # The tap is recorded on the PARENT, marked as an escalation decision.
    parent_row = _get_message(conn, parent_id)
    assert parent_row["state"] == "answered"
    answer = json.loads(parent_row["answer_json"])
    assert answer["via"] == "button"
    assert answer["escalated"] is True

    # The child itself holds no answer — it was cancelled by the cascade.
    child_row = _get_message(conn, child_id)
    assert child_row["state"] == "cancelled"
    assert child_row["answer_json"] is None

    # The feed row carries the marker.
    feed_row = next(row for row in feed if row["id"] == parent_id)
    assert feed_row["via"] == "button"
    assert feed_row["escalated"] is True


@pytest.mark.asyncio
async def test_reply_on_child_marks_parent_answer_and_feed(tmp_path: Path) -> None:
    conn, backend, parent_id, _parent_tg, token_a = _escalation_setup(
        tmp_path, "reply.db", parent_chat=850, child_chat=851
    )
    child_id, child_tg_id = await _escalated_child(conn, backend, parent_id)

    cfg = make_test_config(str(tmp_path / "reply.db"))
    app = create_app(backend=backend, config=cfg)
    async with _run_lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r = await _post_webhook(
                client,
                {
                    "update_id": next(_update_id_seq),
                    "message": {
                        "message_id": next(_update_id_seq),
                        "from": {"id": 7},
                        "chat": {"id": 851},
                        "text": "Ship it Friday",
                        "reply_to_message": {"message_id": child_tg_id},
                    },
                },
            )
            assert r.status_code == 200

            feed = await _fetch_feed(client, token_a)

    parent_row = _get_message(conn, parent_id)
    assert parent_row["state"] == "answered"
    answer = json.loads(parent_row["answer_json"])
    assert answer == {
        "text": "Ship it Friday",
        "via": "reply",
        "escalated": True,
    }

    feed_row = next(row for row in feed if row["id"] == parent_id)
    assert feed_row["answer_text"] == "Ship it Friday"
    assert feed_row["escalated"] is True


@pytest.mark.asyncio
async def test_direct_parent_answer_has_no_marker(tmp_path: Path) -> None:
    conn, backend, parent_id, parent_tg_id, token_a = _escalation_setup(
        tmp_path, "direct.db", parent_chat=860, child_chat=861
    )
    await _escalated_child(conn, backend, parent_id)

    cfg = make_test_config(str(tmp_path / "direct.db"))
    app = create_app(backend=backend, config=cfg)
    async with _run_lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Tap the parent in its own chat — the plain branch.
            r = await _post_webhook(
                client,
                {
                    "update_id": next(_update_id_seq),
                    "callback_query": {
                        "id": f"cbq-{next(_update_id_seq)}",
                        "from": {"id": 7},
                        "data": encode_cb(parent_id, 0),
                        "message": {
                            "message_id": parent_tg_id,
                            "chat": {"id": 860},
                        },
                    },
                },
            )
            assert r.status_code == 200

            feed = await _fetch_feed(client, token_a)

    answer = json.loads(_get_message(conn, parent_id)["answer_json"])
    assert answer["via"] == "button"
    assert "escalated" not in answer

    feed_row = next(row for row in feed if row["id"] == parent_id)
    assert "escalated" not in feed_row


# ===========================================================================
# 5. The losing-copy cancel edit keeps the banner (56 "not changed")
# ===========================================================================


@pytest.mark.asyncio
async def test_cancel_edit_keeps_banner(tmp_path: Path) -> None:
    conn, backend, parent_id, _parent_tg, _token_a = _escalation_setup(
        tmp_path, "cancel.db", parent_chat=870, child_chat=871
    )
    child_id, child_tg_id = await _escalated_child(conn, backend, parent_id)

    await cancel_escalated_children(conn, backend, parent_id)

    edits = [
        c for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == child_tg_id
    ]
    assert len(edits) == 1
    expected_body = render_body(_esc_payload(), "cancelled")
    assert edits[0].kwargs["text"] == BANNER_24H + "\n\n" + expected_body
    assert edits[0].kwargs["keyboard"] is None

    # The banner was still never persisted into the child's payload.
    child_payload = json.loads(_get_message(conn, child_id)["payload_json"])
    assert "escalated copy" not in child_payload["text"]


# ===========================================================================
# 6. D8 pin: a message that never escalates renders byte-identically
# ===========================================================================


@pytest.mark.asyncio
async def test_non_escalating_message_renders_byte_identically(
    app_client: httpx.AsyncClient,
    seeded: dict,
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """Creation render unchanged, and a full tick leaves the row untouched."""
    token = seeded["token"]
    r = await app_client.post(
        "/v1/messages",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "kind": "question",
            "text": "Old-style question?",
            "keyboard": [[{"label": "OK", "value": "ok"}]],
            "ttl_sec": 3600,
        },
    )
    assert r.status_code == 200
    mid = r.json()["message_id"]

    # Byte-exact: plain body + the tag, nothing else — no banner.
    assert backend.sent[0].text == "Old-style question?\n\n#unanswered"

    # A full reaper tick (all passes) neither edits nor re-sends it.
    conn = connect(db_path)
    cfg = make_test_config(db_path)
    await reaper_tick(conn, backend, WaiterRegistry(), cfg, now=_utcnow())
    conn.close()

    sends_for_row = [
        c for c in backend.calls
        if c.method == "send_message" and c.kwargs.get("message_id") == mid
    ]
    assert len(sends_for_row) == 1
    assert backend.sent[0].text == "Old-style question?\n\n#unanswered"
    assert not [
        c for c in backend.calls if c.method == "edit_message"
    ], "a plain open message must not be edited by the tick"
