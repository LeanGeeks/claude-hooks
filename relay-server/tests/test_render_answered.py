"""The answered render composes (epic 57, architecture §2).

An answered row must render ``body + blank line + ✅/✍️ answer`` (+ an
optional italic ``provenance`` line), derived at render time from the row's
``payload_json`` + ``answer_json`` and never persisted back into the payload —
re-rendering is byte-idempotent, and nothing here destroys the body the way
the retired listener stub did (task 57's whole defect).

Two layers are exercised:

* the render functions directly (``render_body`` / ``render_body_row`` on
  dict-shaped rows — both subscript by key, like ``sqlite3.Row``);
* the terminal edit end to end: a real button tap through the webhook performs
  57-04's eager edit (body + answer line, keyboard stripped) inside the webhook
  request, and the cleanup sweep (``reaper._cleanup_sweep`` via ``reaper_tick``)
  ships the byte-identical compose whenever it is left holding the flag — the
  net, not the mechanism.
"""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from relay_server.callback_data import encode as encode_cb
from relay_server.db import connect
from relay_server.reaper import reaper_tick
from relay_server.render import (
    TAG,
    TELEGRAM_TEXT_LIMIT,
    render_body,
    render_body_row,
)
from relay_server.telegram_backend import FakeTelegramBackend
from relay_server.waiters import WaiterRegistry

from tests.conftest import (  # type: ignore[attr-defined]
    make_test_config,
    post_callback_query,
)


# ---- Helpers ---------------------------------------------------------------


def _question_payload(text: str, **extra: object) -> dict:
    """A payload shaped like an open question with one button."""
    payload: dict = {
        "kind": "question",
        "text": text,
        "keyboard": [[{"label": "Yes", "value": "y"}]],
        "reply_required": False,
    }
    payload.update(extra)
    return payload


def _button_answer(label: str = "Yes", value: str = "y", **extra: object) -> dict:
    """``answer_json`` as ``_handle_callback_query`` records it."""
    answer: dict = {"option_idx": 0, "label": label, "value": value, "via": "button"}
    answer.update(extra)
    return answer


def _row(
    payload: dict, state: str, answer: dict | None = None, **columns: object
) -> dict:
    """A row-shaped dict: ``render_body_row`` and ``payload_for`` subscript it
    by key exactly as they would a ``sqlite3.Row``."""
    row = {
        "payload_json": json.dumps(payload),
        "state": state,
        "answer_json": json.dumps(answer) if answer is not None else None,
    }
    row.update(columns)
    return row


# ---- The compose -----------------------------------------------------------


def test_button_answer_composes_body_then_marker() -> None:
    """D2: a button answer renders the body, a blank line, ``✅ <label>``."""
    payload = _question_payload("Deploy h02 to prod?")
    rendered = render_body(payload, "answered", answer=_button_answer("Yes"))
    assert rendered == "Deploy h02 to prod?\n\n✅ Yes"


def test_typed_answer_composes_body_then_text() -> None:
    """D2: a typed answer renders ``✍️ <text>`` below the body."""
    payload = _question_payload("Deploy h02 to prod?", keyboard=None)
    rendered = render_body(
        payload, "answered", answer={"text": "ship it", "via": "reply"}
    )
    assert rendered == "Deploy h02 to prod?\n\n✍️ ship it"


def test_ack_notification_renders_marker_only() -> None:
    """A ``qid=None`` ack: ``kind=notification`` (never tagged even when open)
    and no ``provenance`` in the payload → body plus the marker, nothing else.
    The label comes from the row's own keyboard button ("Acknowledge")."""
    payload = {
        "kind": "notification",
        "text": "[epic-driver 037] ALARM step_timeout h01-export-go",
        "keyboard": [[{"label": "Acknowledge", "value": "qa0"}]],
        "reply_required": False,
    }
    answer = _button_answer("Acknowledge", value="qa0")
    rendered = render_body(payload, "answered", answer=answer)
    assert rendered == (
        "[epic-driver 037] ALARM step_timeout h01-export-go\n\n✅ Acknowledge"
    )


def test_provenance_renders_as_italic_line_and_is_escaped() -> None:
    """D2: an optional send-time ``provenance`` renders as an italic line below
    the answer, HTML-escaped like every other baked-in text."""
    payload = _question_payload(
        "Deploy h02 to prod?", provenance="Q-677 · hyppie-flow"
    )
    rendered = render_body(payload, "answered", answer=_button_answer("Yes"))
    assert rendered == (
        "Deploy h02 to prod?\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>"
    )

    hostile = _question_payload("Deploy h02 to prod?", provenance="a<b>&c")
    rendered = render_body(hostile, "answered", answer=_button_answer("Yes"))
    assert rendered.endswith("\n\n<i>a&lt;b&gt;&amp;c</i>")


def test_answer_line_escapes_answer_text() -> None:
    """A typed answer or label carrying HTML cannot break the edit."""
    payload = _question_payload("Q")
    rendered = render_body(
        payload, "answered", answer={"text": "<b>A & B</b>", "via": "reply"}
    )
    assert rendered == "Q\n\n✍️ &lt;b&gt;A &amp; B&lt;/b&gt;"


def test_button_multi_answer_joins_labels() -> None:
    """A finalized multi-select member renders its joined labels — byte-for-byte
    what the group finalize baked before the compose moved into render.py."""
    answer = {"via": "button_multi", "option_idxs": [0, 2], "labels": ["one", "three"]}
    rendered = render_body_row(_row(_question_payload("Pick"), "answered", answer))
    assert rendered == "Pick\n\n✅ one, three"


def test_answer_json_extra_keys_are_ignored() -> None:
    """57-01 adds ``escalated: True`` to ``answer_json``; the render must not
    choke on it or render it."""
    payload = _question_payload("Deploy h02 to prod?")
    rendered = render_body(
        payload, "answered", answer=_button_answer("Yes", escalated=True)
    )
    assert rendered == "Deploy h02 to prod?\n\n✅ Yes"


def test_long_typed_answer_is_clipped_to_the_telegram_limit() -> None:
    """A typed answer longer than the body can absorb is clipped with an
    ellipsis so the whole message still fits Telegram's cap (brd §2.6)."""
    payload = _question_payload("Q", keyboard=None)
    rendered = render_body(
        payload, "answered", answer={"text": "x" * 5000, "via": "reply"}
    )
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT
    assert rendered.startswith("Q\n\n✍️ ")
    assert rendered.endswith("…")


def test_long_body_is_trimmed_to_fit_rather_than_dropping_the_answer() -> None:
    """The other half of the guard: an over-long *body* yields room at a safe
    boundary so the answer line still ships."""
    payload = _question_payload("word " * 2000, keyboard=None)  # ~10k body
    rendered = render_body(
        payload, "answered", answer={"text": "done", "via": "reply"}
    )
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT
    assert rendered.endswith("\n\n✍️ done")
    assert TAG not in rendered


# ---- Clip give-up order (review 57-03, Issue 1) -----------------------------
#
# The answer line is appended *escaped*, so an answer/provenance whose escaped
# length alone is at or over the cap used to fall out of `_with_suffix` as a
# bare body — no marker, no answer, no provenance, `render_dirty` cleared, no
# retry into a better outcome. The fix's give-up order (brd D2): the marker is
# never dropped, provenance drops whole first, the answer clips last and hard.


@pytest.mark.parametrize("chars", [818, 819, 4096, 8181])
def test_entity_heavy_typed_answer_never_drops_the_answer_line(chars: int) -> None:
    """The review's probe boundary, pinned: an all-``&`` typed answer of 818
    chars escapes to exactly the cap and renders whole; 819 (and anything
    larger) used to render body-only. Every size renders body + ``✍️ `` + the
    answer tail, inside Telegram's cap, ellipsis-clipped once truncating."""
    payload = _question_payload("Q", keyboard=None)
    rendered = render_body(
        payload, "answered", answer={"text": "&" * chars, "via": "reply"}
    )
    assert rendered.startswith("Q\n\n✍️ ")
    assert rendered != "Q"
    assert "&amp;" in rendered
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT
    if chars > 818:
        assert rendered.endswith("…")


def test_oversized_provenance_is_dropped_whole_answer_line_survives() -> None:
    """A ``provenance`` whose escaped length alone is at/over the cap (the
    model bounds it not at all) is dropped *whole* — never partially — while
    body + marker + answer survive (D2: provenance is decoration). A provenance
    that does fit is not dropped: a 4000-char one still ships in full."""
    fitting = render_body(
        _question_payload("Q", provenance="p" * 4000),
        "answered",
        answer=_button_answer("Yes"),
    )
    assert fitting == "Q\n\n✅ Yes\n\n<i>" + "p" * 4000 + "</i>"

    oversized = render_body(
        _question_payload("Q", provenance="p" * 5000),
        "answered",
        answer=_button_answer("Yes"),
    )
    assert oversized == "Q\n\n✅ Yes"


def test_oversized_answer_and_provenance_keep_marker_and_clip_answer() -> None:
    """Both over the cap at once: the provenance goes whole, the answer clips
    hard in escaped space, and the marker stays — the full give-up order."""
    payload = _question_payload("Q", provenance="Q-677")
    rendered = render_body(
        payload, "answered", answer={"text": "&" * 5000, "via": "reply"}
    )
    assert rendered.startswith("Q\n\n✍️ ")
    assert rendered.endswith("…")
    assert "<i>" not in rendered
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT


def test_fitting_provenance_survives_a_body_trim() -> None:
    """The tiers must not over-trigger: a short answer and a provenance that
    fit keep shipping through the ordinary body-trim path, unchanged."""
    payload = _question_payload("word " * 2000, keyboard=None, provenance="Q-677 · ws")
    rendered = render_body(
        payload, "answered", answer={"text": "done", "via": "reply"}
    )
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT
    assert rendered.endswith("\n\n✍️ done\n\n<i>Q-677 · ws</i>")
    assert TAG not in rendered


def test_short_answer_and_provenance_render_byte_identically() -> None:
    """Pin the common path byte for byte: nothing that fits today may change
    by a single character."""
    payload = _question_payload(
        "Deploy h02 to prod?", provenance="Q-677 · hyppie-flow"
    )
    rendered = render_body(payload, "answered", answer=_button_answer("Yes"))
    assert rendered == (
        "Deploy h02 to prod?\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>"
    )


def test_near_cap_body_already_ending_in_the_answer_line_ships_intact() -> None:
    """The tier-1 detector must not misread a coincidental *trim* render as the
    silent drop (review 57-03, pass 2, Issue 1): a near-cap body whose own
    tail already equals the answer line trims to itself inside ``_with_suffix``
    and ships exactly as persisted — no tier-3 ellipsis truncating the body's
    own last word."""
    payload = _question_payload("x" * 4085 + "\n\n✅ Yes")
    rendered = render_body(payload, "answered", answer=_button_answer("Yes"))
    assert rendered == "x" * 4085 + "\n\n✅ Yes"
    assert len(rendered) <= TELEGRAM_TEXT_LIMIT
    assert "…" not in rendered


def test_answered_row_without_answer_json_renders_body_untagged() -> None:
    """An answered row rendered without its answer is today's behaviour, and is
    what PATCH-of-record must keep doing: an old listener's stub PATCH must
    never gain a second ``✅`` line on top of the stub it persists (D8,
    invariant 4). Same for a corrupt/unreadable ``answer_json``."""
    payload = _question_payload("Q")
    assert render_body(payload, "answered") == "Q"
    assert render_body_row(_row(payload, "answered")) == "Q"
    row = _row(payload, "answered")
    row["answer_json"] = "{not json"
    assert render_body_row(row) == "Q"


# ---- Idempotence (state.md invariant 1) ------------------------------------


def test_render_is_byte_idempotent_and_mutates_nothing() -> None:
    """Two renders of the same row are byte-identical, and rendering does not
    touch the row's payload or answer — the ``✅`` line is derived, never
    persisted (P0-2), so the sweep's retry can never stack a second one."""
    payload = _question_payload("Deploy h02 to prod?", provenance="Q-677 · ws")
    answer = _button_answer("Yes", escalated=True)
    row = _row(payload, "answered", answer)
    payload_snapshot = copy.deepcopy(payload)
    answer_snapshot = copy.deepcopy(answer)
    row_snapshot = copy.deepcopy(row)

    first = render_body_row(row)
    second = render_body_row(row)
    assert first == second
    assert "✅ Yes" in first
    assert first.count("✅") == 1
    assert payload == payload_snapshot
    assert answer == answer_snapshot
    assert row == row_snapshot

    # The compose is the *only* place the marker exists: nothing wrote it into
    # the row (asserted above), so a sweep retry — or the eager edit of 57-04 —
    # re-derives the identical bytes instead of stacking a second line. The
    # counter-case (a marker persisted by an old listener's stub PATCH) is the
    # answer-less render pinned by
    # ``test_answered_row_without_answer_json_renders_body_untagged``.


# ---- States that must not change (D8 regression) ---------------------------


def test_cancelled_and_expired_render_untagged_body() -> None:
    """Expiry and cancel renders are untouched by the compose — even a
    cancelled row still carrying a provisional ``answer_json`` (a grouped
    member withdrawn mid-question) must not compose."""
    payload = _question_payload("Q")
    answer = {"text": "half-typed", "via": "reply"}
    assert render_body(payload, "cancelled") == "Q"
    assert render_body(payload, "expired") == "Q"
    assert render_body_row(_row(payload, "cancelled", answer)) == "Q"
    assert render_body_row(_row(payload, "expired", answer)) == "Q"


def test_open_row_with_provisional_answer_still_tagged() -> None:
    """A grouped member mid-selection is open with a ``multi_pending``
    ``answer_json`` — it keeps the tag and gains no answer line."""
    payload = _question_payload("Pick one")
    answer = {"via": "multi_pending", "option_idxs": [0]}
    rendered = render_body_row(_row(payload, "open", answer))
    assert rendered == "Pick one" + "\n\n" + TAG


def test_create_shape_open_renders_tagged() -> None:
    """The create path's exact call shape (D8): open, no answer → tagged body."""
    payload = _question_payload("Q")
    assert render_body(payload, "open") == "Q" + "\n\n" + TAG


# ---- The sweep, the render's first live consumer ---------------------------


async def _create_message(
    client: httpx.AsyncClient, token: str, body: dict
) -> tuple[int, int]:
    r = await client.post(
        "/v1/messages",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    return int(data["message_id"]), int(data["telegram_message_id"])


@pytest.mark.asyncio
async def test_sweep_edits_answered_row_to_body_plus_answer_line(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """Button tap → answer recorded and the *eager* terminal edit (57-04)
    already ships the compose — body + answer line + provenance, keyboard
    stripped — inside the webhook request, clearing ``render_dirty``. The next
    reaper tick's sweep must then find nothing to do, and no later tick may
    re-edit (byte-idempotence end to end). The sweep's own compose is pinned by
    forcing a row back into its net below."""
    token = seeded["token"]
    chat_id = int(seeded["chat_id"])
    body_text = "Deploy h02 to prod?"
    msg_id, tg_id = await _create_message(
        app_client,
        str(token),
        {
            "kind": "question",
            "text": body_text,
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
            "provenance": "Q-677 · hyppie-flow",
        },
    )

    r = await post_callback_query(
        app_client,
        callback_data=encode_cb(msg_id, 0),
        chat_id=chat_id,
        message_id=tg_id,
    )
    assert r.status_code == 200

    conn = connect(db_path)
    row = conn.execute(
        "SELECT state, render_dirty, answer_json, payload_json"
        " FROM messages WHERE id = ?",
        (msg_id,),
    ).fetchone()
    assert row["state"] == "answered"
    assert json.loads(row["answer_json"])["label"] == "Yes"
    # 57-04: the eager edit already ran inside the webhook request and cleared
    # the flag — the sweep is the net, not the mechanism.
    assert row["render_dirty"] == 0
    edits = [
        c
        for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == tg_id
    ]
    assert len(edits) == 1
    assert edits[0].kwargs["text"] == (
        body_text + "\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>"
    )
    assert edits[0].kwargs["keyboard"] is None

    # A tick finds nothing to do: the flag is gone, so the answered render is
    # never stacked onto itself.
    await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    edits_after = [
        c
        for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == tg_id
    ]
    assert len(edits_after) == 1

    # The sweep as *net*, pinned the other way round: a row whose eager edit
    # never landed (render_dirty forced back on) is re-rendered by the sweep to
    # the byte-identical compose — the same text the eager edit shipped above.
    with conn:
        conn.execute(
            "UPDATE messages SET render_dirty = 1 WHERE id = ?", (msg_id,)
        )
    await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))
    edits_swept = [
        c
        for c in backend.calls
        if c.method == "edit_message"
        and c.kwargs.get("telegram_message_id") == tg_id
    ]
    assert len(edits_swept) == 2
    assert edits_swept[1].kwargs["text"] == edits[0].kwargs["text"]
    assert edits_swept[1].kwargs["keyboard"] is None
    flag = conn.execute(
        "SELECT render_dirty FROM messages WHERE id = ?", (msg_id,)
    ).fetchone()
    assert flag["render_dirty"] == 0
    conn.close()


@pytest.mark.asyncio
async def test_sweep_leaves_cancelled_row_as_plain_body(
    app_client: httpx.AsyncClient,
    seeded: dict[str, object],
    backend: FakeTelegramBackend,
    db_path: str,
) -> None:
    """Regression (D8): a cancelled row that lands in the sweep renders as
    today — plain untagged body, no answer line."""
    token = seeded["token"]
    msg_id, tg_id = await _create_message(
        app_client,
        str(token),
        {
            "kind": "question",
            "text": "Cancel me",
            "keyboard": [[{"label": "Yes", "value": "y"}]],
            "ttl_sec": 3600,
        },
    )
    r = await app_client.post(
        f"/v1/messages/{msg_id}/cancel",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200

    conn = connect(db_path)

    def _edits() -> list:
        return [
            c
            for c in backend.calls
            if c.method == "edit_message"
            and c.kwargs.get("telegram_message_id") == tg_id
        ]

    before = len(_edits())  # the cancel path's own body-preserving edit
    assert before >= 1

    # Force the sweep's predicate: a cancel whose Telegram edit never landed
    # leaves the flag set (the net's reason to exist).
    with conn:
        conn.execute(
            "UPDATE messages SET render_dirty = 1 WHERE id = ?", (msg_id,)
        )

    await reaper_tick(conn, backend, WaiterRegistry(), make_test_config(db_path))

    edits = _edits()
    assert len(edits) == before + 1
    assert edits[-1].kwargs["text"] == "Cancel me"
    assert TAG not in edits[-1].kwargs["text"]
    assert edits[-1].kwargs["keyboard"] is None
    conn.close()
