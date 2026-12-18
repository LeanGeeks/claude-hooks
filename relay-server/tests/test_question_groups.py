"""Tests for re-answerable question groups (AskUserQuestion fan-out).

A group is a set of relay messages sharing a ``group_id``. Until every member
has an answer, each stays editable: button taps record a *provisional* choice
and re-render the keyboard with the selection highlighted; a custom text reply
is reflected in the body. Once all members are answered, the relay finalizes the
whole group — strips every keyboard and bakes each choice into the message text.

Covers:
- A tap keeps the message open and highlights the chosen button.
- Re-tapping a different option updates the provisional choice (change of mind).
- The group finalizes (all terminal, keyboards stripped, answers baked) only
  once every member is answered.
- A custom text reply is recorded provisionally and reflected in the body.
- A single-member group finalizes on the first answer.
- A group with a cancelled or expired member is closed whole and accepts no
  further answers (task 61).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from relay_server.callback_data import encode as encode_cb
from relay_server.db import connect
from relay_server.reaper import reaper_tick
from relay_server.render import TAG, TAG_LINE
from relay_server.telegram_backend import TelegramApiError
from relay_server.tokens import generate_token, hash_token
from relay_server.waiters import WaiterRegistry

from tests.conftest import TEST_WEBHOOK_SECRET  # type: ignore[attr-defined]


# ---- Helpers ---------------------------------------------------------------


async def _create_grouped(
    client: httpx.AsyncClient,
    token: str,
    *,
    group_id: str,
    group_total: int,
    options: list[tuple[str, str]],
    text: str = "Pick one",
) -> int:
    """Create one grouped question message; return its relay message_id."""
    body = {
        "kind": "question",
        "text": text,
        "keyboard": [[{"label": label, "value": value}] for label, value in options],
        "reply_required": True,
        "ttl_sec": 60,
        "group_id": group_id,
        "group_total": group_total,
    }
    r = await client.post(
        "/v1/messages",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )
    assert r.status_code == 200, r.text
    return r.json()["message_id"]


async def _create_multi(
    client: httpx.AsyncClient,
    token: str,
    *,
    group_id: str,
    group_total: int,
    options: list[tuple[str, str]],
    text: str = "Pick any",
) -> int:
    """Create a multi-select grouped question (options + a Submit button)."""
    keyboard = [[{"label": label, "value": value}] for label, value in options]
    keyboard.append([{"label": "✓ Submit", "value": "qa_submit"}])
    body = {
        "kind": "question",
        "text": text,
        "keyboard": keyboard,
        "reply_required": True,
        "ttl_sec": 60,
        "group_id": group_id,
        "group_total": group_total,
        "multi_select": True,
    }
    r = await client.post(
        "/v1/messages",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )
    assert r.status_code == 200, r.text
    return r.json()["message_id"]


async def _tap(
    client: httpx.AsyncClient,
    *,
    relay_msg_id: int,
    option_idx: int,
    chat_id: int,
    user_id: int,
    update_id: int,
) -> httpx.Response:
    return await client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": update_id,
            "callback_query": {
                "id": f"cbq-{update_id}",
                "from": {"id": user_id},
                "data": encode_cb(relay_msg_id, option_idx),
                "message": {"message_id": 1000, "chat": {"id": chat_id}},
            },
        },
    )


async def _reply(
    client: httpx.AsyncClient,
    *,
    reply_to_tg_id: int,
    text: str,
    chat_id: int,
    user_id: int,
    update_id: int,
) -> httpx.Response:
    return await client.post(
        f"/telegram/webhook/{TEST_WEBHOOK_SECRET}",
        json={
            "update_id": update_id,
            "message": {
                "message_id": 9000 + update_id,
                "chat": {"id": chat_id},
                "from": {"id": user_id},
                "text": text,
                "reply_to_message_id": reply_to_tg_id,
            },
        },
    )


async def _answer(client: httpx.AsyncClient, token: str, msg_id: int) -> httpx.Response:
    return await client.get(
        f"/v1/messages/{msg_id}/answer",
        headers={"Authorization": f"Bearer {token}"},
    )


def _edits_for(backend, tg_id: int):
    return [
        c
        for c in backend.calls
        if c.method == "edit_message" and c.kwargs["telegram_message_id"] == tg_id
    ]


# ---- Tests -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_tap_keeps_open_and_highlights(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("Yes", "qa0"), ("No", "qa1")],
    )
    await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")],
    )

    r = await _tap(
        app_client, relay_msg_id=m1, option_idx=0,
        chat_id=chat_id, user_id=user_id, update_id=10,
    )
    assert r.status_code == 200

    # Still open — the group is not complete (m2 unanswered).
    assert (await _answer(app_client, token, m1)).status_code == 204

    # The first message (tg id 1000) was re-rendered with the chosen button
    # marked and the keyboard kept live (callback routing preserved).
    edits = _edits_for(backend, 1000)
    assert edits, "expected a highlight edit on the tapped message"
    kb = edits[-1].kwargs["keyboard"]
    assert kb is not None
    assert kb[0][0]["label"].startswith("✅ ")
    assert edits[-1].kwargs["relay_message_id"] == m1
    assert any(c.method == "answer_callback_query" for c in backend.calls)


@pytest.mark.asyncio
async def test_change_of_mind_updates_provisional_choice(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("Yes", "qa0"), ("No", "qa1")],
    )
    m2 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")],
    )

    # Tap "Yes", change mind to "No", both before answering m2.
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)
    await _tap(app_client, relay_msg_id=m1, option_idx=1,
               chat_id=chat_id, user_id=user_id, update_id=11)

    # Highlight always rebuilds from the pristine keyboard: only "No" is marked.
    kb = _edits_for(backend, 1000)[-1].kwargs["keyboard"]
    assert kb[0][0]["label"] == "Yes"  # row 0 unmarked
    assert kb[1][0]["label"] == "✅ No"

    # Finalize the group by answering m2.
    await _tap(app_client, relay_msg_id=m2, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=12)

    a1 = await _answer(app_client, token, m1)
    assert a1.status_code == 200
    assert a1.json()["answer"]["value"] == "qa1"  # the changed choice wins


@pytest.mark.asyncio
async def test_group_finalizes_only_when_all_answered(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("Yes", "qa0"), ("No", "qa1")], text="Q1",
    )
    m2 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")], text="Q2",
    )

    await _tap(app_client, relay_msg_id=m1, option_idx=1,
               chat_id=chat_id, user_id=user_id, update_id=10)
    # m1 answered, m2 not → neither is terminal yet.
    assert (await _answer(app_client, token, m1)).status_code == 204
    assert (await _answer(app_client, token, m2)).status_code == 204

    await _tap(app_client, relay_msg_id=m2, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=11)

    # Both now terminal with their chosen answers.
    a1 = await _answer(app_client, token, m1)
    a2 = await _answer(app_client, token, m2)
    assert a1.json()["answer"]["value"] == "qa1"
    assert a2.json()["answer"]["value"] == "qa0"

    # Finalization stripped both keyboards (keyboard=None) and baked the choice
    # into each body (✅ marker present).
    for tg_id in (1000, 1001):
        final = [e for e in _edits_for(backend, tg_id) if e.kwargs["keyboard"] is None]
        assert final, f"expected a keyboard-stripping finalize edit on {tg_id}"
        assert "✅" in final[-1].kwargs["text"]


@pytest.mark.asyncio
async def test_custom_reply_is_reflected_then_finalizes(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("Yes", "qa0"), ("No", "qa1")],
    )
    m2 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")],
    )

    # Custom text reply to m1 (tg id 1000): provisional, body reflects it,
    # keyboard kept (un-highlighted) so the user can still switch to a button.
    await _reply(app_client, reply_to_tg_id=1000, text="my own answer",
                 chat_id=chat_id, user_id=user_id, update_id=20)
    assert (await _answer(app_client, token, m1)).status_code == 204
    reflect = _edits_for(backend, 1000)[-1]
    assert "✍️" in reflect.kwargs["text"] and "my own answer" in reflect.kwargs["text"]
    assert reflect.kwargs["keyboard"] is not None
    assert all(not b["label"].startswith("✅") for row in reflect.kwargs["keyboard"] for b in row)

    # Answer m2 → group finalizes; m1's recorded answer is the custom text.
    await _tap(app_client, relay_msg_id=m2, option_idx=1,
               chat_id=chat_id, user_id=user_id, update_id=21)
    a1 = (await _answer(app_client, token, m1)).json()
    assert a1["answer"]["via"] == "reply"
    assert a1["answer"]["text"] == "my own answer"


@pytest.mark.asyncio
async def test_baked_answer_text_is_html_escaped(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Baked option labels / replies must be HTML-escaped: outbound edits use
    parse_mode=HTML, so an unescaped ``<``/``&`` would make Telegram reject the
    finalize edit and leave the keyboard un-stripped."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    # Option label with HTML-special chars on the finalizing (button) message.
    m1 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("<b>A & B</b>", "qa0"), ("No", "qa1")],
    )
    m2 = await _create_grouped(
        app_client, token, group_id="g1", group_total=2,
        options=[("X", "qa0"), ("Y", "qa1")],
    )

    # Reply to m2 with special chars, then finalize via a button on m1.
    await _reply(app_client, reply_to_tg_id=1001, text="a < b & c",
                 chat_id=chat_id, user_id=user_id, update_id=30)
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=31)

    final_m1 = [e for e in _edits_for(backend, 1000) if e.kwargs["keyboard"] is None][-1]
    final_m2 = [e for e in _edits_for(backend, 1001) if e.kwargs["keyboard"] is None][-1]
    assert "&lt;b&gt;A &amp; B&lt;/b&gt;" in final_m1.kwargs["text"]
    assert "<b>" not in final_m1.kwargs["text"].split("✅")[-1]
    assert "a &lt; b &amp; c" in final_m2.kwargs["text"]


@pytest.mark.asyncio
async def test_multi_select_toggle_and_submit(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Multi-select: option taps accumulate (each chosen option marked, message
    stays live); the Submit button bakes the joined selection as the answer."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="m", group_total=1,
        options=[("Logging", "qa0"), ("Metrics", "qa1"), ("Caching", "qa2")],
    )

    # Select option 0 and option 2 (leave 1 off). Submit button is flat idx 3.
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)
    await _tap(app_client, relay_msg_id=m1, option_idx=2,
               chat_id=chat_id, user_id=user_id, update_id=11)

    # Still open before Submit, even though it is a single-member group.
    assert (await _answer(app_client, token, m1)).status_code == 204

    # Both chosen options are marked at once (multi-highlight); unchosen show an
    # empty checkbox; Submit is untouched.
    kb = _edits_for(backend, 1000)[-1].kwargs["keyboard"]
    assert kb[0][0]["label"] == "✅ Logging"
    assert kb[1][0]["label"] == "⬜ Metrics"
    assert kb[2][0]["label"] == "✅ Caching"
    assert kb[3][0]["label"] == "✓ Submit"

    # Tap Submit (flat idx 3) → finalizes.
    await _tap(app_client, relay_msg_id=m1, option_idx=3,
               chat_id=chat_id, user_id=user_id, update_id=12)

    a1 = await _answer(app_client, token, m1)
    assert a1.status_code == 200
    ans = a1.json()["answer"]
    assert ans["via"] == "button_multi"
    assert ans["option_idxs"] == [0, 2]
    # Keyboard stripped, both labels baked into the body.
    final = [e for e in _edits_for(backend, 1000) if e.kwargs["keyboard"] is None]
    assert final, "submit should strip the keyboard"
    assert "Logging" in final[-1].kwargs["text"]
    assert "Caching" in final[-1].kwargs["text"]


@pytest.mark.asyncio
async def test_multi_select_toggle_off(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Re-tapping a selected option removes it from the running selection."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="m", group_total=1,
        options=[("A", "qa0"), ("B", "qa1")],
    )
    # Select A, select B, then unselect A → only B remains.
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)
    await _tap(app_client, relay_msg_id=m1, option_idx=1,
               chat_id=chat_id, user_id=user_id, update_id=11)
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=12)

    kb = _edits_for(backend, 1000)[-1].kwargs["keyboard"]
    assert kb[0][0]["label"] == "⬜ A"  # toggled back off
    assert kb[1][0]["label"] == "✅ B"

    await _tap(app_client, relay_msg_id=m1, option_idx=2,  # Submit
               chat_id=chat_id, user_id=user_id, update_id=13)
    ans = (await _answer(app_client, token, m1)).json()["answer"]
    assert ans["option_idxs"] == [1]


@pytest.mark.asyncio
async def test_multi_select_pristine_checkbox_not_stacked(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """The hook ships option buttons already prefixed with ⬜. Re-rendering must
    strip it before applying ✅/⬜ so markers never stack (e.g. no '✅ ⬜ A')."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="m", group_total=1,
        options=[("⬜ A", "qa0"), ("⬜ B", "qa1")],
    )
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)

    kb = _edits_for(backend, 1000)[-1].kwargs["keyboard"]
    assert kb[0][0]["label"] == "✅ A"  # not "✅ ⬜ A"
    assert kb[1][0]["label"] == "⬜ B"


@pytest.mark.asyncio
async def test_multi_select_submit_with_no_selection_keeps_open(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Submitting with nothing selected does not finalize — the message stays
    live so the user can still choose."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="m", group_total=1,
        options=[("A", "qa0"), ("B", "qa1")],
    )
    # Submit (flat idx 2) immediately, nothing toggled.
    await _tap(app_client, relay_msg_id=m1, option_idx=2,
               chat_id=chat_id, user_id=user_id, update_id=10)
    assert (await _answer(app_client, token, m1)).status_code == 204


@pytest.mark.asyncio
async def test_multi_select_pending_does_not_finalize_group(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """A multi-select member with only a running (un-submitted) selection must
    not let the whole group finalize, even when its single-select sibling is
    answered."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="g", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")], text="Q1",
    )
    m2 = await _create_grouped(
        app_client, token, group_id="g", group_total=2,
        options=[("X", "qa0"), ("Y", "qa1")], text="Q2",
    )

    # Toggle an option on the multi-select member, then answer the sibling.
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)
    await _tap(app_client, relay_msg_id=m2, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=11)

    # Neither is terminal: m1 hasn't been submitted yet.
    assert (await _answer(app_client, token, m1)).status_code == 204
    assert (await _answer(app_client, token, m2)).status_code == 204

    # Submit m1 (flat idx 2) → group finalizes.
    await _tap(app_client, relay_msg_id=m1, option_idx=2,
               chat_id=chat_id, user_id=user_id, update_id=12)
    assert (await _answer(app_client, token, m1)).json()["answer"]["via"] == "button_multi"
    assert (await _answer(app_client, token, m2)).json()["answer"]["value"] == "qa0"


# ---- The #unanswered tag across a group's life (19-03) ---------------------


@pytest.mark.asyncio
async def test_group_of_four_finalizes_and_all_four_lose_the_tag(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Every member is tagged while the group waits, and the finalize edit that
    bakes each answer drops the tag on all four at once."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    ids = [
        await _create_grouped(
            app_client, token, group_id="g4", group_total=4,
            options=[("Yes", "qa0"), ("No", "qa1")], text=f"Q{i}",
        )
        for i in range(4)
    ]
    # Every member went out tagged.
    for i, sent in enumerate(backend.sent[-4:]):
        assert sent.text == f"Q{i}" + TAG_LINE

    for n, mid in enumerate(ids):
        await _tap(app_client, relay_msg_id=mid, option_idx=0,
                   chat_id=chat_id, user_id=user_id, update_id=40 + n)

    # The last tap finalized the group: keyboards stripped, answers baked, and
    # not one of the four still carries the tag.
    for i, tg_id in enumerate(range(1000, 1004)):
        final = [e for e in _edits_for(backend, tg_id) if e.kwargs["keyboard"] is None]
        assert final, f"expected a finalize edit on {tg_id}"
        text = final[-1].kwargs["text"]
        assert text == f"Q{i}\n\n✅ Yes"
        assert TAG not in text
        assert (await _answer(app_client, token, ids[i])).status_code == 200


@pytest.mark.asyncio
async def test_highlight_re_render_keeps_the_tag(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """A provisional tap re-renders the body while the message is still open —
    the tag must survive, not be dropped by a call site rendering its own text."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="g2", group_total=2,
        options=[("Yes", "qa0"), ("No", "qa1")], text="Q1",
    )
    await _create_grouped(
        app_client, token, group_id="g2", group_total=2,
        options=[("A", "qa0"), ("B", "qa1")], text="Q2",
    )
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=50)

    render = _edits_for(backend, 1000)[-1]
    assert render.kwargs["text"] == "Q1" + TAG_LINE
    assert render.kwargs["keyboard"] is not None


@pytest.mark.asyncio
async def test_multi_select_toggle_keeps_the_tag(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    """Toggling options re-renders repeatedly while the message stays open: the
    tag must survive every toggle and never double."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_multi(
        app_client, token, group_id="m", group_total=1,
        options=[("A", "qa0"), ("B", "qa1")], text="Pick any",
    )
    for n, idx in enumerate((0, 1, 0)):
        await _tap(app_client, relay_msg_id=m1, option_idx=idx,
                   chat_id=chat_id, user_id=user_id, update_id=60 + n)
        text = _edits_for(backend, 1000)[-1].kwargs["text"]
        assert text == "Pick any" + TAG_LINE
        assert text.count(TAG) == 1

    # Submit (flat idx 2) → terminal, tag gone.
    await _tap(app_client, relay_msg_id=m1, option_idx=2,
               chat_id=chat_id, user_id=user_id, update_id=70)
    final = [e for e in _edits_for(backend, 1000) if e.kwargs["keyboard"] is None][-1]
    assert TAG not in final.kwargs["text"]


@pytest.mark.asyncio
async def test_single_member_group_finalizes_immediately(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])  # type: ignore[arg-type]
    user_id = int(seeded["bound_user_id"])  # type: ignore[arg-type]

    m1 = await _create_grouped(
        app_client, token, group_id="solo", group_total=1,
        options=[("Yes", "qa0"), ("No", "qa1")],
    )
    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=10)

    a1 = await _answer(app_client, token, m1)
    assert a1.status_code == 200
    assert a1.json()["answer"]["value"] == "qa0"
    final = [e for e in _edits_for(backend, 1000) if e.kwargs["keyboard"] is None]
    assert final, "single-member group should finalize on first answer"


# ---- A group with a closed member (task 61) --------------------------------


_YES_NO = [("Yes", "qa0"), ("No", "qa1")]


async def _cancel(
    client: httpx.AsyncClient, token: object, msg_id: int
) -> httpx.Response:
    return await client.post(
        f"/v1/messages/{msg_id}/cancel",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _group_of(client: httpx.AsyncClient, token, n: int, gid: str = "g61") -> list[int]:
    return [
        await _create_grouped(
            client, token, group_id=gid, group_total=n, options=_YES_NO, text=f"Q{i}"
        )
        for i in range(n)
    ]


def _db_row(db_path: str, msg_id: int) -> dict:
    conn = connect(db_path)
    try:
        return dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        )
    finally:
        conn.close()


def _db_exec(db_path: str, sql: str, args: tuple) -> None:
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(sql, args)
    finally:
        conn.close()


def _toasts(backend) -> list:
    return [
        c.kwargs.get("text")
        for c in backend.calls
        if c.method == "answer_callback_query"
    ]


@pytest.mark.asyncio
async def test_cancelling_one_member_closes_its_siblings(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    token = seeded["token"]
    m1, m2, m3 = await _group_of(app_client, token, 3)
    _db_exec(
        db_path, "UPDATE messages SET nudge_tg_message_id = 555 WHERE id = ?", (m1,)
    )

    # The incident's order: the first member is the one nobody cancels.
    assert (await _cancel(app_client, token, m2)).status_code == 200

    for mid, tg_id in ((m1, 1000), (m3, 1002)):
        row = _db_row(db_path, mid)
        assert row["state"] == "cancelled"
        assert row["render_dirty"] == 0
        assert row["next_nudge_at"] is None
        last = _edits_for(backend, tg_id)[-1]
        assert last.kwargs["keyboard"] is None
        assert TAG not in last.kwargs["text"]
        assert (await _answer(app_client, token, mid)).json()["state"] == "cancelled"
    assert _db_row(db_path, m1)["nudge_tg_message_id"] is None, "reminder left behind"

    # The client goes on to cancel the rest, as every cleanup path does.
    assert (await _cancel(app_client, token, m1)).status_code == 200
    assert (await _cancel(app_client, token, m3)).status_code == 200


@pytest.mark.asyncio
async def test_closing_a_sibling_wakes_its_long_poll(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend
) -> None:
    token = seeded["token"]
    m1, m2 = await _group_of(app_client, token, 2)

    poll = asyncio.create_task(
        app_client.get(
            f"/v1/messages/{m1}/answer?wait=20",
            headers={"Authorization": f"Bearer {token}"},
        )
    )
    await asyncio.sleep(0.1)
    await _cancel(app_client, token, m2)
    r = await asyncio.wait_for(poll, timeout=5)
    assert r.json()["state"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_as", ["cancelled", "expired"])
@pytest.mark.parametrize("multi", [False, True])
async def test_tap_on_a_dead_group_is_refused_and_closes_it(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend,
    db_path: str,
    closed_as: str,
    multi: bool,
) -> None:
    """A member left open by an older relay, an expiry, or an in-flight send."""
    token = seeded["token"]
    create = _create_multi if multi else _create_grouped
    m1 = await create(app_client, token, group_id="g", group_total=2, options=_YES_NO)
    m2 = await create(app_client, token, group_id="g", group_total=2, options=_YES_NO)
    _db_exec(db_path, "UPDATE messages SET state = ? WHERE id = ?", (closed_as, m2))

    await _tap(
        app_client, relay_msg_id=m1, option_idx=1,
        chat_id=int(seeded["chat_id"]), user_id=int(seeded["bound_user_id"]),
        update_id=60,
    )

    row = _db_row(db_path, m1)
    assert row["state"] == "cancelled"
    assert row["answer_json"] is None, "a tap nobody waits for was recorded"
    assert _toasts(backend) == ["No longer waiting for an answer"]
    assert _edits_for(backend, 1000)[-1].kwargs["keyboard"] is None


@pytest.mark.asyncio
async def test_dead_group_is_not_submitted_by_its_last_tap(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    """A provisional answer on the closed member must not complete the group."""
    token = seeded["token"]
    chat_id, user_id = int(seeded["chat_id"]), int(seeded["bound_user_id"])
    m1, m2 = await _group_of(app_client, token, 2)
    await _tap(app_client, relay_msg_id=m2, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=61)
    _db_exec(db_path, "UPDATE messages SET state = 'cancelled' WHERE id = ?", (m2,))

    await _tap(app_client, relay_msg_id=m1, option_idx=0,
               chat_id=chat_id, user_id=user_id, update_id=62)

    assert _db_row(db_path, m1)["state"] == "cancelled"
    assert _db_row(db_path, m1)["answer_seq"] is None, "reached the answer feed"
    assert _toasts(backend)[-1] == "No longer waiting for an answer"


@pytest.mark.asyncio
async def test_reply_to_a_dead_group_says_so(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    token = seeded["token"]
    m1, m2 = await _group_of(app_client, token, 2)
    _db_exec(db_path, "UPDATE messages SET state = 'cancelled' WHERE id = ?", (m2,))

    await _reply(
        app_client, reply_to_tg_id=1000, text="my answer",
        chat_id=int(seeded["chat_id"]), user_id=int(seeded["bound_user_id"]),
        update_id=63,
    )

    row = _db_row(db_path, m1)
    assert row["state"] == "cancelled"
    assert row["answer_json"] is None
    sent = [c.kwargs["text"] for c in backend.calls if c.method == "send_text"]
    assert sent == ["That one's already been handled."]


@pytest.mark.asyncio
async def test_lost_sibling_edit_is_retried_by_the_sweep(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    token = seeded["token"]
    m1, m2 = await _group_of(app_client, token, 2)
    real = backend.edit_message

    async def _edit(**kwargs):
        if kwargs["telegram_message_id"] == 1000:
            raise TelegramApiError(0, "transport: ConnectError: ")
        await real(**kwargs)

    backend.edit_message = _edit
    assert (await _cancel(app_client, token, m2)).status_code == 200
    row = _db_row(db_path, m1)
    assert (row["state"], row["render_dirty"]) == ("cancelled", 1)

    backend.edit_message = real
    conn = connect(db_path)
    try:
        await reaper_tick(conn, backend, WaiterRegistry())
    finally:
        conn.close()
    assert TAG not in _edits_for(backend, 1000)[-1].kwargs["text"]
    assert _db_row(db_path, m1)["render_dirty"] == 0


@pytest.mark.asyncio
async def test_cancel_leaves_other_groups_and_installations_alone(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    token = seeded["token"]
    # A second installation bound to the same chat (production has one).
    other_token = generate_token()
    _db_exec(
        db_path,
        "INSERT INTO installations(label, token_hash, telegram_chat_id,"
        " bound_user_id, created_at) VALUES ('other', ?, 42, 7, datetime('now'))",
        (hash_token(other_token),),
    )
    m1, m2 = await _group_of(app_client, token, 2, gid="same")
    other_group, _ = await _group_of(app_client, token, 2, gid="different")
    (other_inst,) = await _group_of(app_client, other_token, 1, gid="same")

    await _cancel(app_client, token, m1)

    assert _db_row(db_path, m2)["state"] == "cancelled"
    assert _db_row(db_path, other_group)["state"] == "open"
    assert _db_row(db_path, other_inst)["state"] == "open"


@pytest.mark.asyncio
async def test_late_cancel_of_an_answered_group_changes_nothing(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    token = seeded["token"]
    chat_id, user_id = int(seeded["chat_id"]), int(seeded["bound_user_id"])
    m1, m2 = await _group_of(app_client, token, 2)
    for n, mid in enumerate((m1, m2)):
        await _tap(app_client, relay_msg_id=mid, option_idx=0,
                   chat_id=chat_id, user_id=user_id, update_id=70 + n)

    assert (await _cancel(app_client, token, m1)).status_code == 200
    assert _db_row(db_path, m1)["state"] == "answered"
    assert _db_row(db_path, m2)["state"] == "answered"


@pytest.mark.asyncio
async def test_member_still_being_sent_is_closed_once_it_lands(
    app_client: httpx.AsyncClient, seeded: dict[str, object], backend, db_path: str
) -> None:
    """The group is cancelled while its last member's send is in flight. That
    member has no Telegram id to edit yet, and must not be left live."""
    token = seeded["token"]
    (m1,) = await _group_of(app_client, token, 1)
    sending, release = asyncio.Event(), asyncio.Event()
    real = backend.send_message

    async def _slow_send(**kwargs):
        sending.set()
        await release.wait()
        return await real(**kwargs)

    backend.send_message = _slow_send
    create = asyncio.create_task(_group_of(app_client, token, 1))
    await asyncio.wait_for(sending.wait(), timeout=5)
    assert (await _cancel(app_client, token, m1)).status_code == 200
    release.set()
    (m2,) = await asyncio.wait_for(create, timeout=5)

    row = _db_row(db_path, m2)
    assert row["telegram_message_id"] == 1001
    assert (row["state"], row["render_dirty"]) == ("cancelled", 0)
    last = _edits_for(backend, 1001)[-1]
    assert last.kwargs["keyboard"] is None
    assert TAG not in last.kwargs["text"]
