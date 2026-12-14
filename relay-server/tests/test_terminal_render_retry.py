"""A terminal edit lost to a passing failure is retried, not forgotten.

Live row 10593: a cancel's tag edit lost its connection to Telegram, the flag
that would have had it retried was already cleared, and the closed question
kept ``#unanswered`` with no buttons. The cancel endpoint was fixed first
(tests/test_messages.py); the same flaw sat in the expiry pass, in the cancel
of escalated copies, and in the cleanup sweep, which cleared the flag after
its one retry whatever the outcome. These tests pin all three:

- expiry and the copy cancel set ``render_dirty`` in the flip and clear it only
  once the edit lands (or can never land);
- the sweep keeps the flag on a transient failure (transport, 429, 5xx) and
  clears it on Telegram's verdict about the message (any other 4xx);
- the sweep's retry of a cancelled copy keeps the escalation banner.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from relay_server.reaper import cancel_escalated_children, escalation_banner, reaper_tick
from relay_server.render import TAG
from relay_server.telegram_backend import (
    FakeTelegramBackend,
    TelegramApiError,
    is_transient,
)
from relay_server.tokens import hash_token
from relay_server.waiters import WaiterRegistry

from tests.test_relay_nudge_escalation import (  # type: ignore[attr-defined]
    _get_message,
    _insert_installation,
    _insert_message,
    _setup_db,
    _utcnow,
)

UTC = timezone.utc

TRANSPORT = TelegramApiError(0, "transport: ConnectError: ")
GONE = TelegramApiError(400, "Bad Request: message to edit not found")


def _failing_edits(
    backend: FakeTelegramBackend, exc: TelegramApiError, times: int
) -> None:
    """Make the next *times* ``edit_message`` calls raise *exc*.

    A refused call is not recorded, so ``_edits`` counts only edits that
    reached the chat.
    """
    real = backend.edit_message
    left = [times]

    async def _edit(**kwargs):
        if left[0] > 0:
            left[0] -= 1
            raise exc
        await real(**kwargs)

    backend.edit_message = _edit  # type: ignore[method-assign]


def _edits(backend: FakeTelegramBackend, tg_id: int) -> list:
    return [
        c
        for c in backend.calls
        if c.method == "edit_message" and c.kwargs.get("telegram_message_id") == tg_id
    ]


# ---- is_transient -----------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [(0, True), (429, True), (500, True), (502, True), (400, False), (404, False)],
)
def test_is_transient(status: int, expected: bool) -> None:
    assert is_transient(TelegramApiError(status, "x")) is expected


# ---- expiry -----------------------------------------------------------------


def _expired_parent(conn, now: datetime, *, tg: int = 7100) -> int:
    inst_id, _ = _insert_installation(conn, chat_id=700, label="exp")
    return _insert_message(
        conn, inst_id, chat_id=700, tg_message_id=tg,
        expires_at=now - timedelta(seconds=1),
    )


@pytest.mark.asyncio
async def test_expiry_edit_lands_and_clears_the_flag(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    now = _utcnow()
    mid = _expired_parent(conn, now)

    await reaper_tick(conn, backend, WaiterRegistry(), now=now)

    row = _get_message(conn, mid)
    assert row["state"] == "expired"
    assert row["render_dirty"] == 0
    assert len(_edits(backend, 7100)) == 1, "a landed edit needs no sweep retry"


@pytest.mark.asyncio
async def test_expiry_edit_lost_to_the_network_is_retried_next_tick(
    tmp_path: Path,
) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    now = _utcnow()
    mid = _expired_parent(conn, now)
    # The expiry edit and the same tick's sweep retry both lose the connection.
    _failing_edits(backend, TRANSPORT, times=2)

    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    row = _get_message(conn, mid)
    assert row["state"] == "expired"
    assert row["render_dirty"] == 1, "the tag edit failed, yet nothing will retry it"
    assert _edits(backend, 7100) == []

    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    edits = _edits(backend, 7100)
    assert len(edits) == 1
    assert TAG not in edits[0].kwargs["text"]
    assert edits[0].kwargs["text"] == "test?"
    assert _get_message(conn, mid)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_expiry_edit_of_a_deleted_message_is_not_retried_forever(
    tmp_path: Path,
) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    now = _utcnow()
    mid = _expired_parent(conn, now)
    _failing_edits(backend, GONE, times=10)

    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    # Expiry left the flag, the sweep tried once, Telegram said the message is
    # gone: that is an answer about the message, so the flag is retired.
    assert _get_message(conn, mid)["render_dirty"] == 0


# ---- cancelled escalated copies -------------------------------------------


def _parent_and_child(conn, *, child_tg: int = 7201) -> tuple[int, int, dict]:
    inst_a, _ = _insert_installation(conn, chat_id=720, label="esc-a")
    _, token_b = _insert_installation(conn, chat_id=721, label="esc-b")
    payload = {
        "kind": "question",
        "text": "Which way?",
        "keyboard": [[{"label": "Left", "value": "l"}]],
        "escalate_after_sec": 86400,
    }
    parent = _insert_message(
        conn, inst_a, chat_id=720, tg_message_id=7200, payload=payload,
        escalate_to_token_hash=hash_token(token_b),
    )
    child = _insert_message(
        conn, inst_a, chat_id=721, tg_message_id=child_tg, payload=payload,
        parent_message_id=parent,
        expires_at=datetime(9999, 12, 31, tzinfo=UTC),
    )
    return parent, child, payload


@pytest.mark.asyncio
async def test_copy_cancel_edit_lands_and_clears_the_flag(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    parent, child, _ = _parent_and_child(conn)

    await cancel_escalated_children(conn, backend, parent)

    row = _get_message(conn, child)
    assert row["state"] == "cancelled"
    assert row["render_dirty"] == 0


@pytest.mark.asyncio
async def test_copy_cancel_edit_lost_is_retried_with_its_banner(
    tmp_path: Path,
) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    parent, child, payload = _parent_and_child(conn)
    _failing_edits(backend, TRANSPORT, times=1)

    await cancel_escalated_children(conn, backend, parent)
    row = _get_message(conn, child)
    assert row["state"] == "cancelled"
    assert row["render_dirty"] == 1

    await reaper_tick(conn, backend, WaiterRegistry())
    edits = _edits(backend, 7201)
    assert len(edits) == 1
    text = edits[0].kwargs["text"]
    # 56 "not changed": the banner stays on a cancelled copy, also when the
    # sweep is the one that writes it.
    assert text == f"{escalation_banner(payload)}\n\nWhich way?"
    assert TAG not in text
    assert _get_message(conn, child)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_sweep_keeps_the_banner_on_a_flagged_cancelled_copy(
    tmp_path: Path,
) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    _, child, payload = _parent_and_child(conn)
    with conn:
        conn.execute(
            "UPDATE messages SET state = 'cancelled', render_dirty = 1 WHERE id = ?",
            (child,),
        )

    await reaper_tick(conn, backend, WaiterRegistry())

    edits = _edits(backend, 7201)
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == f"{escalation_banner(payload)}\n\nWhich way?"


@pytest.mark.asyncio
async def test_unsent_copy_is_never_flagged(tmp_path: Path) -> None:
    """A copy whose send never landed has no message to edit."""
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    parent, child, _ = _parent_and_child(conn, child_tg=0)

    await cancel_escalated_children(conn, backend, parent)
    await reaper_tick(conn, backend, WaiterRegistry())

    assert _get_message(conn, child)["render_dirty"] == 0
    assert _edits(backend, 0) == []


# ---- the sweep's own retry --------------------------------------------------


def _dirty_cancelled_row(conn, *, tg: int = 7300) -> int:
    inst_id, _ = _insert_installation(conn, chat_id=730, label="sweep")
    mid = _insert_message(
        conn, inst_id, chat_id=730, tg_message_id=tg, state="cancelled"
    )
    with conn:
        conn.execute("UPDATE messages SET render_dirty = 1 WHERE id = ?", (mid,))
    return mid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        TRANSPORT,
        TelegramApiError(429, "Too Many Requests: retry after 5"),
        TelegramApiError(502, "Bad Gateway"),
    ],
)
async def test_sweep_keeps_the_flag_on_a_transient_failure(
    tmp_path: Path, exc: TelegramApiError
) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    mid = _dirty_cancelled_row(conn)
    _failing_edits(backend, exc, times=1)

    await reaper_tick(conn, backend, WaiterRegistry())
    assert _get_message(conn, mid)["render_dirty"] == 1

    await reaper_tick(conn, backend, WaiterRegistry())
    assert len(_edits(backend, 7300)) == 1
    assert _get_message(conn, mid)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_sweep_clears_the_flag_on_telegrams_verdict(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    mid = _dirty_cancelled_row(conn)
    _failing_edits(backend, GONE, times=1)

    await reaper_tick(conn, backend, WaiterRegistry())
    assert _get_message(conn, mid)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_sweep_never_edits_a_row_without_a_telegram_id(tmp_path: Path) -> None:
    conn = _setup_db(tmp_path)
    backend = FakeTelegramBackend()
    mid = _dirty_cancelled_row(conn, tg=0)

    await reaper_tick(conn, backend, WaiterRegistry())
    assert _edits(backend, 0) == []
    assert _get_message(conn, mid)["render_dirty"] == 0
