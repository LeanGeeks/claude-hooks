"""The eager terminal edit at tap time (epic 57, architecture §3 / P0-3).

Every webhook path that flips a row to ``answered`` via ``_record_answer``
ships the terminal render — 57-03's compose (body + answer line + optional
provenance) with ``keyboard=None`` — as one ``editMessageText`` *inside the
webhook request* (D3): no dependency on any client machine being awake, no
30 s sweep wait. The reaper's cleanup sweep stays the failure net: it retries
only when the eager edit could not land.

Pinned here:

* one edit per answer (invariant 3), with the needs-edit predicate's both arms
  (``render_dirty`` from a tagged row, the keyboard of a never-flagged
  ack-notification);
* failure containment — a rejected edit never fails the webhook answer, and
  ``is_not_modified`` (a race's expected outcome) counts as accepted;
* the parent-attributed tap edits the *parent's* chat message and keeps the
  child-copy cancellation order;
* D8 — the grouped (reflect/finalize) flow is untouched;
* the mixed-version race — an old listener's PATCH-of-record landing after the
  eager edit stubs the body (last write wins, accepted degradation) and crashes
  nothing.

Section 8 adds 57-08's force-reply arm: a question with **no buttons** goes out
under the force_reply prompt and Telegram refuses *every* edit of it, so its
terminal write is not an edit at all — the same 57-03 compose is **sent** as a
confirmation reply under the original message (budget invariant 3's letter
becomes "one edit or one confirmation send"), with the sent id recorded in
``payload_json[confirmed_reply_msg_id]`` before ``render_dirty`` is cleared so
no path can double-send — the guard re-read from the database just before the
send, so even a caller holding a stale row snapshot cannot re-send either.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, AsyncIterator

import httpx
import pytest

from relay_server.app import create_app
from relay_server.callback_data import encode as encode_cb
from relay_server.db import connect, init_schema
from relay_server.reaper import reaper_tick, send_answered_confirmation
from relay_server.render import TAG, render_body_row
from relay_server.telegram_backend import (
    FakeCall,
    FakeTelegramBackend,
    TelegramApiError,
)
from relay_server.tokens import generate_token, hash_token
from relay_server.waiters import WaiterRegistry

from tests.conftest import (  # type: ignore[attr-defined]
    TEST_WEBHOOK_SECRET,
    _run_lifespan,
    make_test_config,
)


# ---- Fake backend variants -------------------------------------------------


class RejectedFirstEditBackend(FakeTelegramBackend):
    """The first ``edit_message`` is rejected; later ones behave normally.

    The rejection is *not* recorded in ``calls`` — the flag it leaves behind
    and the sweep's later edit are the observables the net test asserts on.
    """

    def __init__(self) -> None:
        super().__init__()
        self.rejected_one = False

    async def edit_message(self, **kwargs: Any) -> None:  # type: ignore[override]
        if not self.rejected_one:
            self.rejected_one = True
            raise TelegramApiError(400, "Bad Request: message to edit not found")
        await super().edit_message(**kwargs)


class NotModifiedEditBackend(FakeTelegramBackend):
    """Every ``edit_message`` is recorded, then rejected as a no-op."""

    async def edit_message(self, **kwargs: Any) -> None:  # type: ignore[override]
        self.calls.append(FakeCall("edit_message", kwargs))
        raise TelegramApiError(400, "Bad Request: message is not modified")


class RejectedFirstReplyBackend(FakeTelegramBackend):
    """The first ``send_reply`` is rejected; later ones behave normally.

    The 57-08 twin of :class:`RejectedFirstEditBackend`: the eager
    confirmation send fails, so the flag it leaves behind and the sweep's
    later send are the observables the net test asserts on.
    """

    def __init__(self) -> None:
        super().__init__()
        self.rejected_one = False

    async def send_reply(self, **kwargs: Any) -> int:  # type: ignore[override]
        if not self.rejected_one:
            self.rejected_one = True
            raise TelegramApiError(400, "Bad Request: chat not found")
        return await super().send_reply(**kwargs)


# ---- Helpers ---------------------------------------------------------------


@asynccontextmanager
async def _client_with(
    backend: FakeTelegramBackend, db_path: str
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(backend=backend, config=make_test_config(db_path))
    transport = httpx.ASGITransport(app=app)
    async with _run_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as ac:
            yield ac


async def _create_message(
    client: httpx.AsyncClient, token: str, body: dict
) -> tuple[int, int]:
    r = await client.post(
        "/v1/messages", json=body, headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    return int(data["message_id"]), int(data["telegram_message_id"])


_update_seq = iter(range(50_000, 60_000))


async def _tap(
    client: httpx.AsyncClient,
    *,
    data: str,
    chat_id: int,
    tg_message_id: int,
    cb_id: str = "cbq-1",
) -> httpx.Response:
    """Post a callback_query update with a fresh update_id (dedup LRU)."""
    return await client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": next(_update_seq),
            "callback_query": {
                "id": cb_id,
                "from": {"id": 7},
                "data": data,
                "message": {
                    "message_id": tg_message_id,
                    "chat": {"id": chat_id},
                },
            },
        },
    )


def _edits_for(backend: FakeTelegramBackend, tg_message_id: int) -> list:
    return [
        c
        for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == tg_message_id
    ]


def _replies_for(backend: FakeTelegramBackend, tg_message_id: int) -> list:
    """Reply-shaped sends quoting ``tg_message_id`` (the 57-08 confirmations)."""
    return [
        r
        for r in backend.replies
        if r.reply_to_message_id == tg_message_id
    ]


def _row(db_path: str, message_id: int):
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT state, render_dirty, answer_json, payload_json"
            " FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
    finally:
        conn.close()


# ---- 1. One eager edit, inside the webhook request --------------------------


@pytest.mark.asyncio
async def test_tap_issues_exactly_one_eager_edit_inside_the_webhook_request(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """D3: the terminal edit fires within the webhook call that records the
    answer — exactly one ``editMessageText``, the 57-03 compose (body + answer
    line + provenance), keyboard stripped — not a sweep tick later."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Deploy h02 to prod?",
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
            "provenance": "Q-677 · hyppie-flow",
        },
    )
    assert _edits_for(backend, tg_id) == []

    r = await _tap(
        app_client, data=encode_cb(msg_id, 0), chat_id=chat_id, tg_message_id=tg_id
    )
    assert r.status_code == 200

    # No reaper ever ran in this test: the edit below can only have come from
    # the webhook request itself.
    edits = _edits_for(backend, tg_id)
    assert len(edits) == 1
    assert edits[0].kwargs["chat_id"] == chat_id
    assert edits[0].kwargs["text"] == (
        "Deploy h02 to prod?\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>"
    )
    assert edits[0].kwargs["keyboard"] is None
    assert TAG not in edits[0].kwargs["text"]

    row = _row(db_path, msg_id)
    assert row["state"] == "answered"
    # The eager edit's accept cleared the flag — the sweep will find nothing.
    assert row["render_dirty"] == 0

    # The toast path is unchanged: the tap still gets its answerCallbackQuery.
    toasts = [c for c in backend.calls if c.method == "answer_callback_query"]
    assert [t.kwargs["text"] for t in toasts] == ["Answered: Yes"]


@pytest.mark.asyncio
async def test_typed_reply_gets_the_same_eager_edit(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """The other door to the plain branch: an ungrouped typed reply composes
    the ✍️ line just the same — one edit, keyboard stripped, flag cleared."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "What should I name it?",
            "keyboard": [[{"label": "Foo", "value": "f"}]],
            "reply_required": True,
            "ttl_sec": 3600,
        },
    )
    r = await app_client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": next(_update_seq),
            "message": {
                "message_id": 4100,
                "chat": {"id": chat_id},
                "from": {"id": 7},
                "text": "call it bar",
                "reply_to_message_id": tg_id,
            },
        },
    )
    assert r.status_code == 200

    edits = _edits_for(backend, tg_id)
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == "What should I name it?\n\n✍️ call it bar"
    assert edits[0].kwargs["keyboard"] is None
    assert _row(db_path, msg_id)["render_dirty"] == 0


# ---- 2. The ack-notification arm of the predicate ---------------------------


@pytest.mark.asyncio
async def test_ack_notification_keyboard_only_still_gets_the_edit(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """``kind="notification"`` → ``awaits_human`` false → never
    ``render_dirty``; the keyboard arm of the predicate is what sends the
    edit — the alarm body survives the ack (task 57's whole defect)."""
    token = str(seeded["token"])
    alarm = "[epic-driver 037] ALARM step_timeout h01-export-go"
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "notification",
            "text": alarm,
            "keyboard": [[{"label": "Acknowledge", "value": "qa0"}]],
            "ttl_sec": 3600,
        },
    )
    r = await _tap(
        app_client,
        data=encode_cb(msg_id, 0),
        chat_id=int(seeded["chat_id"]),
        tg_message_id=tg_id,
    )
    assert r.status_code == 200

    # Never flagged — proving the edit below was driven by the keyboard, not
    # the sweep's predicate.
    row = _row(db_path, msg_id)
    assert row["state"] == "answered"
    assert row["render_dirty"] == 0

    edits = _edits_for(backend, tg_id)
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == alarm + "\n\n✅ Acknowledge"
    assert edits[0].kwargs["keyboard"] is None


@pytest.mark.asyncio
async def test_untagged_keyboardless_row_gets_no_eager_edit(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
) -> None:
    """The predicate's negative: an idle notification (no tag, no keyboard)
    answered by text needs no edit and gets none — the sweep's own predicate,
    so the two never disagree."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "notification",
            "text": "session went idle",
            "reply_required": True,
            "ttl_sec": 3600,
        },
    )
    r = await app_client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": next(_update_seq),
            "message": {
                "message_id": 4200,
                "chat": {"id": chat_id},
                "from": {"id": 7},
                "text": "ok",
                "reply_to_message_id": tg_id,
            },
        },
    )
    assert r.status_code == 200
    assert _edits_for(backend, tg_id) == []


# ---- 3. Second tap: no edit, toast path -------------------------------------


@pytest.mark.asyncio
async def test_second_tap_on_terminal_row_is_toast_only(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
) -> None:
    """``_record_answer`` returns False on a terminal row → no second edit
    (invariant 3), and the callback still gets its toast."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Ship it?",
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
        },
    )
    first = await _tap(
        app_client,
        data=encode_cb(msg_id, 0),
        chat_id=chat_id,
        tg_message_id=tg_id,
        cb_id="cbq-1",
    )
    assert first.status_code == 200
    assert len(_edits_for(backend, tg_id)) == 1

    second = await _tap(
        app_client,
        data=encode_cb(msg_id, 0),
        chat_id=chat_id,
        tg_message_id=tg_id,
        cb_id="cbq-2",
    )
    assert second.status_code == 200
    assert len(_edits_for(backend, tg_id)) == 1, "a terminal row was re-edited"

    toasts = [c for c in backend.calls if c.method == "answer_callback_query"]
    assert [t.kwargs["text"] for t in toasts] == ["Answered: Yes", "Already answered"]


# ---- 4. Failure containment: the sweep is the net ---------------------------


@pytest.mark.asyncio
async def test_failed_eager_edit_leaves_flag_and_next_sweep_edits(
    seeded: dict[str, object], db_path: str
) -> None:
    """A rejected eager edit never fails the webhook answer (the flip is
    already durable); ``render_dirty`` stays set and the *next sweep* ships
    the same compose — the net, demonstrably."""
    backend = RejectedFirstEditBackend()
    async with _client_with(backend, db_path) as client:
        token = str(seeded["token"])
        chat_id = int(seeded["chat_id"])
        msg_id, tg_id = await _create_message(
            client,
            token,
            {
                "kind": "question",
                "text": "Deploy h02 to prod?",
                "keyboard": [[{"label": "Yes", "value": "y"}]],
                "ttl_sec": 3600,
            },
        )
        r = await _tap(
            client, data=encode_cb(msg_id, 0), chat_id=chat_id, tg_message_id=tg_id
        )
        # The webhook itself succeeds — failure containment.
        assert r.status_code == 200
        row = _row(db_path, msg_id)
        assert row["state"] == "answered"
        assert row["render_dirty"] == 1
        assert _edits_for(backend, tg_id) == []

    conn = connect(db_path)
    try:
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    finally:
        conn.close()

    edits = _edits_for(backend, tg_id)
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == "Deploy h02 to prod?\n\n✅ Yes"
    assert edits[0].kwargs["keyboard"] is None
    assert _row(db_path, msg_id)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_is_not_modified_on_the_eager_edit_clears_the_flag(
    seeded: dict[str, object], db_path: str
) -> None:
    """``is_not_modified`` is a race's expected outcome, not a failure: the
    message already reads exactly this way (sweep, PATCH, double delivery), so
    the flag is cleared and the sweep is left nothing to retry."""
    backend = NotModifiedEditBackend()
    async with _client_with(backend, db_path) as client:
        token = str(seeded["token"])
        chat_id = int(seeded["chat_id"])
        msg_id, tg_id = await _create_message(
            client,
            token,
            {
                "kind": "question",
                "text": "Deploy h02 to prod?",
                "keyboard": [[{"label": "Yes", "value": "y"}]],
                "ttl_sec": 3600,
            },
        )
        r = await _tap(
            client, data=encode_cb(msg_id, 0), chat_id=chat_id, tg_message_id=tg_id
        )
        assert r.status_code == 200
        assert _row(db_path, msg_id)["render_dirty"] == 0
        assert len(_edits_for(backend, tg_id)) == 1  # attempted, rejected as no-op

    conn = connect(db_path)
    try:
        calls_before = len(backend.calls)
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
        assert len(backend.calls) == calls_before, (
            "the sweep retried an edit whose flag the eager path cleared"
        )
    finally:
        conn.close()


# ---- 5. The parent-attributed tap edits the parent --------------------------


@pytest.mark.asyncio
async def test_parent_attributed_tap_edits_parent_then_cancels_children(
    tmp_path,
) -> None:
    """A tap on an escalated copy records the answer on the parent, edits the
    *parent's* chat message (its body + ✅, no banner), and still cancels the
    child copies — the parent's edit first, the cancellation edits after, in
    the existing order."""
    db_path = str(tmp_path / "parent.db")
    conn = connect(db_path)
    init_schema(conn)
    parent_chat, child_chat = 940, 941
    parent_tg = parent_chat * 10

    def _install(chat_id: int, label: str) -> str:
        token = generate_token()
        with conn:
            conn.execute(
                "INSERT INTO installations(label, token_hash, telegram_chat_id,"
                " bound_user_id, created_at)"
                " VALUES (?, ?, ?, 7, datetime('now'))",
                (label, hash_token(token), chat_id),
            )
        return token

    _install(parent_chat, "a")
    token_b = _install(child_chat, "b")
    payload = {
        "kind": "question",
        "text": "Should we ship it?",
        "keyboard": [[{"label": "Yes", "value": "yes"}]],
        "escalate_after_sec": 86400,
    }
    now = datetime.now(UTC)
    with conn:
        cur = conn.execute(
            "INSERT INTO messages(installation_id, telegram_chat_id,"
            " telegram_message_id, kind, payload_json, state, created_at,"
            " expires_at, escalate_at, escalate_to_token_hash)"
            " VALUES (1, ?, ?, 'question', ?, 'open', ?, ?, ?, ?)",
            (
                parent_chat,
                parent_tg,
                json.dumps(payload),
                now.isoformat(),
                (now + timedelta(hours=12)).isoformat(),
                (now - timedelta(seconds=1)).isoformat(),
                hash_token(token_b),
            ),
        )
        parent_id = int(cur.lastrowid)

    backend = FakeTelegramBackend()
    # One tick escalates: the child copy is sent to the escalation chat.
    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    child = conn.execute(
        "SELECT id, telegram_message_id FROM messages WHERE parent_message_id = ?",
        (parent_id,),
    ).fetchone()
    assert child is not None
    child_id, child_tg = int(child["id"]), int(child["telegram_message_id"])
    conn.close()

    async with _client_with(backend, db_path) as client:
        r = await _tap(
            client,
            data=encode_cb(child_id, 0),
            chat_id=child_chat,
            tg_message_id=child_tg,
        )
        assert r.status_code == 200

    # The parent's chat message got exactly one edit: its own body plus the
    # answer line — no banner (the banner belongs to the copy alone).
    parent_edits = _edits_for(backend, parent_tg)
    assert len(parent_edits) == 1
    assert parent_edits[0].kwargs["chat_id"] == parent_chat
    assert parent_edits[0].kwargs["text"] == "Should we ship it?\n\n✅ Yes"
    assert parent_edits[0].kwargs["keyboard"] is None

    # The losing copy is cancelled with its banner kept (56 "not changed")...
    child_edits = _edits_for(backend, child_tg)
    assert len(child_edits) == 1
    assert child_edits[0].kwargs["chat_id"] == child_chat
    assert child_edits[0].kwargs["text"].startswith("⏳ No answer in 24h")
    assert child_edits[0].kwargs["keyboard"] is None

    # ...and the existing order held: parent terminal edit, then child cancel.
    order = [c.kwargs.get("telegram_message_id") for c in backend.calls]
    assert order.index(parent_tg) < order.index(child_tg)

    conn = connect(db_path)
    try:
        parent_row = conn.execute(
            "SELECT state, answer_json, render_dirty FROM messages WHERE id = ?",
            (parent_id,),
        ).fetchone()
        assert parent_row["state"] == "answered"
        assert parent_row["render_dirty"] == 0
        assert json.loads(parent_row["answer_json"])["escalated"] is True
        child_row = conn.execute(
            "SELECT state FROM messages WHERE id = ?", (child_id,)
        ).fetchone()
        assert child_row["state"] == "cancelled"
    finally:
        conn.close()


# ---- 6. D8: the grouped flow is untouched -----------------------------------


@pytest.mark.asyncio
async def test_grouped_flow_reflect_and_finalize_untouched(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
) -> None:
    """A grouped (AskUserQuestion) member is *not* a ``_record_answer`` row:
    the first tap must reflect — tagged body, keyboard still live, merely
    highlighted — and only the group-completing tap finalizes with
    ``keyboard=None``. No eager terminal edit fires in between (D8)."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    first_id, first_tg = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Question A",
            "keyboard": [[{"label": "A1", "value": "a1"}]],
            "ttl_sec": 3600,
            "group_id": "g-1",
            "group_total": 2,
        },
    )
    second_id, second_tg = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Question B",
            "keyboard": [[{"label": "B1", "value": "b1"}]],
            "ttl_sec": 3600,
            "group_id": "g-1",
            "group_total": 2,
        },
    )

    # First tap: reflect, not finalize — the keyboard stays live (highlighted)
    # and the member stays open and tagged.
    r = await _tap(
        app_client,
        data=encode_cb(first_id, 0),
        chat_id=chat_id,
        tg_message_id=first_tg,
    )
    assert r.status_code == 200
    reflect_edits = _edits_for(backend, first_tg)
    assert len(reflect_edits) == 1
    assert reflect_edits[0].kwargs["keyboard"] is not None, (
        "the group was incomplete — the keyboard must stay live"
    )
    assert reflect_edits[0].kwargs["text"].endswith(TAG)

    # Second tap: the group finalizes — every member gets exactly one
    # keyboard=None edit carrying its compose.
    r = await _tap(
        app_client,
        data=encode_cb(second_id, 0),
        chat_id=chat_id,
        tg_message_id=second_tg,
        cb_id="cbq-2",
    )
    assert r.status_code == 200
    for tg_id, text in ((first_tg, "Question A\n\n✅ A1"), (second_tg, "Question B\n\n✅ B1")):
        edits = _edits_for(backend, tg_id)
        assert [e.kwargs["keyboard"] for e in edits][-1] is None
        assert edits[-1].kwargs["text"] == text


# ---- 7. Mixed versions: PATCH-of-record after the eager edit -----------------


@pytest.mark.asyncio
async def test_patch_of_record_after_the_eager_edit_degrades_last_write_wins(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """An old listener's PATCH landing after the eager edit (the mixed-version
    race, architecture §7) crashes nothing: the stub becomes the canonical
    body — last write wins, accepted degradation (invariant 4) — the flag
    stays clear, and the sweep does not double-edit on top of it."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Deploy h02 to prod?",
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
            "provenance": "Q-677 · hyppie-flow",
        },
    )
    r = await _tap(
        app_client, data=encode_cb(msg_id, 0), chat_id=chat_id, tg_message_id=tg_id
    )
    assert r.status_code == 200
    assert len(_edits_for(backend, tg_id)) == 1

    # The old listener finalizes with its two-line stub, PATCH-of-record.
    stub = "✅ Yes\n\nQ-677 · hyppie-flow"
    r = await app_client.patch(
        f"/v1/messages/{msg_id}",
        headers={"Authorization": f"Bearer {token}"},
        json={"text": stub},
    )
    assert r.status_code == 200, r.text

    row = _row(db_path, msg_id)
    assert row["state"] == "answered"
    assert row["render_dirty"] == 0
    assert json.loads(row["payload_json"])["text"] == stub

    # The chat now shows the stub (the accepted degradation), and neither a
    # sweep tick nor anything else stacks a second ✅ onto it.
    edits = _edits_for(backend, tg_id)
    assert edits[-1].kwargs["text"] == stub
    conn = connect(db_path)
    try:
        calls_before = len(backend.calls)
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
        assert len(backend.calls) == calls_before
    finally:
        conn.close()


# ---- 8. The force-reply arm (57-08) -----------------------------------------
#
# A question with no buttons is sent under Telegram's force_reply prompt and
# the Bot API refuses every edit of such a message — 57-04's editMessageText
# burned itself on that refusal and the row stayed visibly unanswered. Its
# terminal write is the confirmation REPLY: the same compose, sent under the
# original, id-recorded before the flag clears.

_update_seq_fr = iter(range(70_000, 80_000))


async def _plain_reply_fr(
    client: httpx.AsyncClient,
    *,
    chat_id: int,
    tg_message_id: int,
    text: str,
) -> httpx.Response:
    """Post a typed reply update with a fresh update_id (dedup LRU)."""
    update_id = next(_update_seq_fr)
    return await client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": update_id,
            "message": {
                "message_id": 6000 + update_id % 1000,
                "chat": {"id": chat_id},
                "from": {"id": 7},
                "text": text,
                "reply_to_message_id": tg_message_id,
            },
        },
    )


@pytest.mark.asyncio
async def test_typed_reply_on_force_reply_question_sends_one_confirmation_reply(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """A typed answer on a no-buttons question ships exactly ONE confirmation
    reply — the full 57-03 compose (body + ✍️ + provenance), quoting the
    original — performs NO edit call at all, clears ``render_dirty`` inside
    the webhook request, and records the sent id in the payload."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "What should I name it?",
            "reply_required": True,
            "ttl_sec": 3600,
            "provenance": "Q-669 · hyppie-flow",
        },
    )
    # The fake classifies the send the way the real Bot API does: no buttons
    # + a typed answer wanted = the force_reply prompt, uneditable forever.
    assert tg_id in backend.uneditable

    r = await _plain_reply_fr(
        app_client, chat_id=chat_id, tg_message_id=tg_id, text="call it bar"
    )
    assert r.status_code == 200

    # No edit call — the doomed editMessageText is skipped entirely.
    assert _edits_for(backend, tg_id) == []

    # Exactly one reply, carrying the full answered compose, as a quote.
    replies = _replies_for(backend, tg_id)
    assert len(replies) == 1
    assert replies[0].chat_id == chat_id
    assert replies[0].text == (
        "What should I name it?\n\n✍️ call it bar\n\n<i>Q-669 · hyppie-flow</i>"
    )

    # The flag is cleared and the sent id is recorded, atomically enough for
    # the sweep to see: accept-then-record.
    row = _row(db_path, msg_id)
    assert row["state"] == "answered"
    assert row["render_dirty"] == 0
    payload = json.loads(row["payload_json"])
    assert payload["confirmed_reply_msg_id"] == replies[0].message_id


@pytest.mark.asyncio
async def test_failed_confirmation_send_leaves_flag_and_next_sweep_sends_once(
    seeded: dict[str, object], db_path: str
) -> None:
    """A rejected confirmation send never fails the webhook answer (the flip
    is already durable); ``render_dirty`` stays set and nothing is recorded —
    and the *next sweep* sends the same compose exactly once, records the id,
    and clears the flag."""
    backend = RejectedFirstReplyBackend()
    async with _client_with(backend, db_path) as client:
        token = str(seeded["token"])
        chat_id = int(seeded["chat_id"])
        msg_id, tg_id = await _create_message(
            client,
            token,
            {
                "kind": "question",
                "text": "What should I name it?",
                "reply_required": True,
                "ttl_sec": 3600,
            },
        )
        r = await _plain_reply_fr(
            client, chat_id=chat_id, tg_message_id=tg_id, text="call it foo"
        )
        # The webhook itself succeeds — failure containment.
        assert r.status_code == 200
        row = _row(db_path, msg_id)
        assert row["state"] == "answered"
        assert row["render_dirty"] == 1
        assert "confirmed_reply_msg_id" not in json.loads(row["payload_json"])
        assert _replies_for(backend, tg_id) == []

    conn = connect(db_path)
    try:
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    finally:
        conn.close()

    replies = _replies_for(backend, tg_id)
    assert len(replies) == 1
    assert replies[0].text == "What should I name it?\n\n✍️ call it foo"
    assert replies[0].reply_to_message_id == tg_id
    row = _row(db_path, msg_id)
    assert row["render_dirty"] == 0
    payload = json.loads(row["payload_json"])
    assert payload["confirmed_reply_msg_id"] == replies[0].message_id


@pytest.mark.asyncio
async def test_confirmation_recorded_with_flag_set_sends_nothing(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """The accept-then-clear-failed window: the send landed and the id was
    recorded, but the flag clear did not — the state is exactly "confirmed id
    in the payload, ``render_dirty = 1``". The next tick sends NOTHING and
    merely clears the flag; the window cannot double-send."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "What should I name it?",
            "reply_required": True,
            "ttl_sec": 3600,
        },
    )
    r = await _plain_reply_fr(
        app_client, chat_id=chat_id, tg_message_id=tg_id, text="call it baz"
    )
    assert r.status_code == 200
    assert len(_replies_for(backend, tg_id)) == 1
    assert _row(db_path, msg_id)["render_dirty"] == 0

    # Force the window state by hand: the confirmation is recorded (the send
    # landed) but the flag clear failed, leaving ``render_dirty = 1``.
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE messages SET render_dirty = 1 WHERE id = ?", (msg_id,)
            )
        calls_before = len(backend.calls)
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    finally:
        conn.close()

    # No second confirmation — the recorded id is the one-shot guard.
    assert len(_replies_for(backend, tg_id)) == 1
    row = _row(db_path, msg_id)
    assert row["render_dirty"] == 0
    assert (
        json.loads(row["payload_json"])["confirmed_reply_msg_id"]
        == backend.replies[0].message_id
    )
    # The tick's only Telegram calls were the sweep's bookkeeping on other
    # rows — none for this one (it had no nudge and sent nothing).
    assert len(backend.calls) == calls_before


@pytest.mark.asyncio
async def test_second_answer_on_confirmed_force_reply_row_sends_nothing(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """A second typed reply aimed at the now-terminal row records nothing and
    sends nothing: the row is no longer open, so the answer door never opens
    twice and the confirmation stays exactly one."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "What should I name it?",
            "reply_required": True,
            "ttl_sec": 3600,
        },
    )
    first = await _plain_reply_fr(
        app_client, chat_id=chat_id, tg_message_id=tg_id, text="call it one"
    )
    assert first.status_code == 200
    assert len(_replies_for(backend, tg_id)) == 1

    second = await _plain_reply_fr(
        app_client, chat_id=chat_id, tg_message_id=tg_id, text="call it two"
    )
    assert second.status_code == 200

    assert len(_replies_for(backend, tg_id)) == 1, "a terminal row re-confirmed"
    assert _edits_for(backend, tg_id) == []
    row = _row(db_path, msg_id)
    assert json.loads(row["answer_json"])["text"] == "call it one"
    assert row["render_dirty"] == 0


@pytest.mark.asyncio
async def test_keyboard_class_still_edits_and_never_replies(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
) -> None:
    """Byte-identity and budget for the keyboard class under 57-08: a button
    tap still gets exactly one ``editMessageText`` with the same 57-03
    compose — and no confirmation reply, ever. The send replaces the refused
    edit for the force-reply class only."""
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "Deploy h02 to prod?",
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
            "provenance": "Q-677 · hyppie-flow",
        },
    )
    assert tg_id not in backend.uneditable

    r = await _tap(
        app_client, data=encode_cb(msg_id, 0), chat_id=chat_id, tg_message_id=tg_id
    )
    assert r.status_code == 200

    edits = _edits_for(backend, tg_id)
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == (
        "Deploy h02 to prod?\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>"
    )
    assert edits[0].kwargs["keyboard"] is None
    assert _replies_for(backend, tg_id) == []


@pytest.mark.asyncio
async def test_parent_attributed_force_reply_confirms_in_parent_chat_then_cancels_children(
    tmp_path,
) -> None:
    """A typed reply on a keyboard-less escalated copy records the answer on
    the parent; the confirmation reply lands in the *parent's* chat, quoting
    the *parent's* message, before the child copies are cancelled in the
    existing order."""
    db_path = str(tmp_path / "parent_fr.db")
    conn = connect(db_path)
    init_schema(conn)
    parent_chat, child_chat = 950, 951
    parent_tg = parent_chat * 10

    def _install(chat_id: int, label: str) -> str:
        token = generate_token()
        with conn:
            conn.execute(
                "INSERT INTO installations(label, token_hash, telegram_chat_id,"
                " bound_user_id, created_at)"
                " VALUES (?, ?, ?, 7, datetime('now'))",
                (label, hash_token(token), chat_id),
            )
        return token

    _install(parent_chat, "a")
    token_b = _install(child_chat, "b")
    payload = {
        "kind": "question",
        "text": "What should we call it?",
        "reply_required": True,
        "escalate_after_sec": 86400,
        "provenance": "Q-670 · hyppie-flow",
    }
    now = datetime.now(UTC)
    with conn:
        cur = conn.execute(
            "INSERT INTO messages(installation_id, telegram_chat_id,"
            " telegram_message_id, kind, payload_json, state, created_at,"
            " expires_at, escalate_at, escalate_to_token_hash)"
            " VALUES (1, ?, ?, 'question', ?, 'open', ?, ?, ?, ?)",
            (
                parent_chat,
                parent_tg,
                json.dumps(payload),
                now.isoformat(),
                (now + timedelta(hours=12)).isoformat(),
                (now - timedelta(seconds=1)).isoformat(),
                hash_token(token_b),
            ),
        )
        parent_id = int(cur.lastrowid)

    backend = FakeTelegramBackend()
    # One tick escalates: the copy is sent to the escalation chat.
    await reaper_tick(conn, backend, WaiterRegistry(), now=now)
    child = conn.execute(
        "SELECT id, telegram_message_id FROM messages WHERE parent_message_id = ?",
        (parent_id,),
    ).fetchone()
    assert child is not None
    child_id, child_tg = int(child["id"]), int(child["telegram_message_id"])
    conn.close()

    async with _client_with(backend, db_path) as client:
        r = await _plain_reply_fr(
            client, chat_id=child_chat, tg_message_id=child_tg, text="call it foo"
        )
        assert r.status_code == 200

    # The parent's chat got exactly one confirmation REPLY quoting the
    # parent's message — body + ✍️ + provenance, no banner (the banner
    # belongs to the copy alone) — and no edit (Telegram would refuse it).
    confirmations = _replies_for(backend, parent_tg)
    assert len(confirmations) == 1
    assert confirmations[0].chat_id == parent_chat
    assert confirmations[0].text == (
        "What should we call it?\n\n✍️ call it foo\n\n<i>Q-670 · hyppie-flow</i>"
    )
    assert _edits_for(backend, parent_tg) == []

    # The losing copy is cancelled with its banner kept, in the existing
    # order: the parent's confirmation first, the child's cancel after.
    child_edits = _edits_for(backend, child_tg)
    assert len(child_edits) == 1
    assert child_edits[0].kwargs["chat_id"] == child_chat
    assert child_edits[0].kwargs["text"].startswith("⏳ No answer in 24h")
    order = [
        c.kwargs.get("telegram_message_id", c.kwargs.get("reply_to_message_id"))
        for c in backend.calls
    ]
    assert order.index(parent_tg) < order.index(child_tg)

    conn = connect(db_path)
    try:
        parent_row = conn.execute(
            "SELECT state, answer_json, render_dirty, payload_json"
            " FROM messages WHERE id = ?",
            (parent_id,),
        ).fetchone()
        assert parent_row["state"] == "answered"
        assert parent_row["render_dirty"] == 0
        assert json.loads(parent_row["answer_json"])["escalated"] is True
        assert (
            json.loads(parent_row["payload_json"])["confirmed_reply_msg_id"]
            == confirmations[0].message_id
        )
        child_row = conn.execute(
            "SELECT state FROM messages WHERE id = ?", (child_id,)
        ).fetchone()
        assert child_row["state"] == "cancelled"
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_stale_snapshot_racing_the_record_sends_nothing(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """The fetch-staleness window (review 57-08 Issue 1): a sweep tick that
    fetched the row while the eager write was mid-flight holds a snapshot
    with neither the confirmation id recorded nor the flag cleared — on the
    caller's snapshot guard alone, both actors pass and both send. The
    helper's pre-send re-read of ``payload_json`` closes it: the latecomer
    sees the id in the database, returns ``"already"``, and sends nothing.

    How the staleness is constructed — the two-actor interleave, faithful
    because the staleness arises at fetch time exactly as in production:
    the row is hand-flipped to the mid-flight state (``_record_answer``'s
    UPDATE has landed — answered, flag set, no id yet), the tick-side
    snapshot is SELECTed *then*, and only afterwards does the eager side
    run its real guarded send-and-record. Both actors go through the
    production helper — the seam both real callers funnel into; driving a
    stale snapshot through the webhook or ``reaper_tick`` is impossible,
    since each re-fetches fresh. The settled behavior is pinned by a
    following production tick: nothing sent, flag retired, one
    confirmation total.
    """
    token = str(seeded["token"])
    chat_id = int(seeded["chat_id"])
    msg_id, tg_id = await _create_message(
        app_client,
        token,
        {
            "kind": "question",
            "text": "What should I name it?",
            "reply_required": True,
            "ttl_sec": 3600,
        },
    )
    assert tg_id in backend.uneditable

    conn = connect(db_path)
    try:
        # The mid-flight state: `_record_answer`'s flip has landed (answered,
        # flagged, next nudge retired) and the confirmation id is not recorded
        # yet — exactly what a 30 s sweep tick fetches inside the sub-second
        # eager write.
        with conn:
            conn.execute(
                "UPDATE messages SET state = 'answered', render_dirty = 1,"
                " answer_json = ?, answered_at = datetime('now'),"
                " next_nudge_at = NULL WHERE id = ?",
                (json.dumps({"text": "call it bar"}), msg_id),
            )

        # The tick-side fetch, taken BEFORE the eager write lands — this
        # staleness in the caller's hand is the window being closed.
        stale_row = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (msg_id,)
        ).fetchone()
        assert "confirmed_reply_msg_id" not in json.loads(stale_row["payload_json"])

        # Actor 1 — the eager write lands: a fresh fetch passes both guards
        # (no id in the database yet), the send records it. The flag is left
        # set afterwards (the accept-then-clear-failed state, equally
        # reachable) so the closing tick below shows the caller's fall-through
        # to the clear.
        fresh_row = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (msg_id,)
        ).fetchone()
        outcome = await send_answered_confirmation(
            conn,
            backend,
            row=fresh_row,
            text=render_body_row(fresh_row),
            message_id=msg_id,
        )
        assert outcome == "sent"
        replies = _replies_for(backend, tg_id)
        assert len(replies) == 1
        assert replies[0].text == "What should I name it?\n\n✍️ call it bar"

        # Actor 2 — the tick's helper call, holding the pre-record snapshot:
        # its snapshot guard passes (no id in it), the pre-send re-read does
        # not. No second reply, and the recorded id is left untouched — the
        # helper itself never clears the flag; that stays the caller's job.
        outcome = await send_answered_confirmation(
            conn,
            backend,
            row=stale_row,
            text=render_body_row(stale_row),
            message_id=msg_id,
        )
        assert outcome == "already"
        assert len(_replies_for(backend, tg_id)) == 1, "the stale tick re-sent"
        row = conn.execute(
            "SELECT payload_json, render_dirty FROM messages WHERE id = ?",
            (msg_id,),
        ).fetchone()
        assert (
            json.loads(row["payload_json"])["confirmed_reply_msg_id"]
            == replies[0].message_id
        )
        assert row["render_dirty"] == 1

        # The settled behavior, through the production sweep caller: the
        # tick's own fetch hits the confirmation arm, the helper answers
        # "already" again, and the caller falls through to the flag clear —
        # the row retires with still exactly one confirmation.
        calls_before = len(backend.calls)
        await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    finally:
        conn.close()

    assert len(_replies_for(backend, tg_id)) == 1
    row = _row(db_path, msg_id)
    assert row["render_dirty"] == 0
    assert (
        json.loads(row["payload_json"])["confirmed_reply_msg_id"]
        == _replies_for(backend, tg_id)[0].message_id
    )
    # The tick's only Telegram calls were bookkeeping on other rows — none
    # for this one (no nudge, nothing sent).
    assert len(backend.calls) == calls_before
