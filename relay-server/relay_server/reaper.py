"""Background reaper: expire stale messages, nudge, sweep, purge idem keys.

Phase 5 background task — runs on a configurable interval (default 30 s).

Epic 19-04 added two passes beside expiry (brd §6). Both are wrapped so that no
nudge failure can reach the expiry pass, which runs first and is unchanged in
shape: **the tick must never die** and a chat the bot cannot talk to must not
cost anyone their TTL.

What it does each tick
----------------------
1. **Expired messages** — rows with ``state = 'open' AND expires_at < now``:
   - Transitions state to ``'expired'`` in the DB.
   - Best-effort ``edit_message`` re-rendering the canonical body, followed by
     the ``edit_reply_markup(..., keyboard=None)`` keyboard strip.  **This
     reverses task 05's "Option A"** (keyboard-only strip, no text edit), which
     rejected the extra ``editMessageText`` as unjustified rate-limit surface.
     Epic 19 is the justification: an expired message must lose its
     ``#unanswered`` tag or Telegram's hashtag search — the pending-work index —
     starts listing work nobody is waiting on (brd §4.3).  The reversal is to be
     written up in ``tasks/05_telegram_prompt_lifecycle_management.md`` by
     task 19-06.
   - Notifies the WaiterRegistry so any parked long-polls wake up immediately
     and return ``state=expired`` instead of waiting for their timeout.
   - Evicts the WaiterRegistry event after notification (memory hygiene — the
     reaper is the natural cleanup point for terminal states; no further
     notifications are expected once a message is terminal).

   - Deletes any live nudge the row owns and clears the ladder columns, in the
     same place the tag is stripped (brd §5.7): expiry is one of the four
     server-side terminal transitions that must not leak a nudge.

2. **Cleanup sweep** (19-04) — rows that have **left** ``open`` still carrying a
   tag (``render_dirty = 1``) or a nudge (``nudge_tg_message_id IS NOT NULL``).
   No other sweep in the codebase looks at non-open rows, and ``_record_answer``
   — the fifth terminal path (brd §2.2) — reaches Telegram not at all: it flips
   ``state`` in SQLite and returns, leaving the tag and the nudge to the hook's
   PATCH, which never arrives if the machine sleeps mid-request. This pass is
   the backstop (state.md 2026-08-16, invariant 10). In the normal case the
   PATCH or cancel render has already cleared the flag and this pass costs
   nothing.

3. **Nudge pass** (19-04) — rows ``state = 'open' AND next_nudge_at < now``,
   coalesced to **one nudge per group and one per chat per tick** (brd §5.3),
   with availability resolved **once per chat** (brd §6). ``next_nudge_at`` is
   NULL unless a chat ran ``/nudge on``, so an unconfigured relay never reaches
   past the first SELECT (invariant 4).

4. **Binding codes** — left untouched.  The ``GET /v1/bindings/{code}``
   endpoint already returns HTTP 410 for expired codes.  No-op; documented here
   for completeness.

5. **Idempotency keys** — rows whose ``created_at`` is older than 24 h are
   deleted.  These are safe to purge because the 24 h window is generous
   relative to any realistic retry horizon; clients that retried within the
   window already have a stored response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from .availability import (
    Window,
    advance_active,
    is_active,
    next_active_start,
    parse_nudge_schedule,
    parse_nudge_schedule_with_repeat,
    parse_windows,
)
from .config import RelayConfig
from .db import RecipientRow, load_recipient, run_in_thread
from .models import NEVER_EXPIRES
from .render import (
    TAG,
    awaits_human,
    is_force_reply_row,
    payload_for,
    render_body,
    render_body_row,
    strip_tag,
)
from .telegram_backend import (
    TelegramApiError,
    TelegramBackend,
    TelegramForbidden,
    is_not_editable,
    is_not_modified,
    is_transient,
)
from .waiters import WaiterRegistry

logger = logging.getLogger(__name__)

# How long idempotency keys are retained before deletion.
_IDEM_RETENTION_HOURS = 24

# Upper bound on nudge sends in a single tick. One send per chat per tick means
# the *per-chat* rate is bounded by the tick interval (30 s) and never
# approaches brd §2.7's ~1 msg/s, but a relay serving very many chats could
# still burst against Telegram's global ceiling. Chats over the bound keep their
# due times and are picked up by the next tick, oldest work first.
_MAX_NUDGE_SENDS_PER_TICK = 20

# How much of the target's body the nudge quotes. Deliberately short: the
# reply-quote already shows the message (brd §5.2), so this line only has to be
# recognisable in a notification preview.
_NUDGE_SNIPPET_LIMIT = 160
_NUDGE_HEAD = "⏳ still waiting"
_NUDGE_SEP = " — "

# The body is HTML (``PARSE_MODE``), so a raw first line can carry an opening
# tag whose close lives further down — sending that fragment would fail to
# parse and cost us the whole nudge. Tags are dropped; entity references are
# already escaped and are kept as they are.
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_PARTIAL_ENTITY_RE = re.compile(r"&[#A-Za-z0-9]*$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Nudge scheduling helpers — shared with ``app.py`` (create-time seeding and    #
# the terminal transitions that own a nudge). They live here because the reaper #
# is the nudge engine and ``app.py`` already imports this module; the reverse   #
# import would be a cycle.                                                     #
# --------------------------------------------------------------------------- #


def recipient_windows(recipient: RecipientRow) -> list[Window] | None:
    """Availability windows for a recipient, or ``None`` for always-available.

    ``recipients.windows_json`` holds a canonical **spec string**, not JSON,
    despite the column name — every reader parses it with
    :func:`availability.parse_windows` (state.md, 19-02). An unparseable spec
    degrades to always-available rather than silencing a chat's nudges.
    """
    if not recipient.windows_json:
        return None
    try:
        return parse_windows(recipient.windows_json)
    except ValueError:
        logger.warning(
            "reaper: unparseable windows %r for chat %s; treating as"
            " always available",
            recipient.windows_json,
            recipient.telegram_chat_id,
        )
        return None


def nudge_ladder(recipient: RecipientRow, config: RelayConfig) -> list[timedelta]:
    """The chat's nudge ladder, capped at ``config.nudge_max`` rungs.

    Per-chat schedule wins over ``config.nudge_default_schedule``; the cap is
    applied here so a schedule stored before the cap was lowered cannot buy a
    fourth 03:00 notification.
    """
    spec = recipient.nudge_schedule or config.nudge_default_schedule
    ladder: list[timedelta]
    try:
        ladder = parse_nudge_schedule(spec, max(1, int(config.nudge_max)))
    except ValueError:
        logger.warning(
            "reaper: unparseable nudge schedule %r for chat %s; falling back to"
            " the server default",
            spec,
            recipient.telegram_chat_id,
        )
        try:
            ladder = parse_nudge_schedule(
                config.nudge_default_schedule, max(1, int(config.nudge_max))
            )
        except ValueError:
            logger.error(
                "reaper: server default nudge schedule %r is unparseable;"
                " nudges disabled for chat %s",
                config.nudge_default_schedule,
                recipient.telegram_chat_id,
            )
            return []
    return ladder[: max(0, int(config.nudge_max))]


def next_nudge_due(
    now: datetime,
    recipient: RecipientRow,
    config: RelayConfig,
    *,
    nudge_count: int,
    windows: list[Window] | None,
) -> datetime | None:
    """When the ``nudge_count``-th nudge of this row falls due, or ``None``.

    ``None`` means *never again*: the ladder is spent (the cap is reached — and
    it is checked here, before any send, so an off-by-one cannot become a fourth
    notification) or the chat's windows are never active (19-01's
    ``advance_active`` contract).

    Each rung is measured from the previous event — creation for the first,
    the last nudge for the rest — in **active** time (brd §3.4), which is why
    ``advance_active`` and not plain addition. ``windows`` is passed in rather
    than resolved here so a tick can resolve availability once per chat.
    """
    ladder = nudge_ladder(recipient, config)
    if nudge_count < 0 or nudge_count >= len(ladder):
        return None
    return advance_active(now, ladder[nudge_count], recipient.tz, windows)


def _row_nudge_schedule(
    row,  # sqlite3.Row — typed loosely to avoid a circular import
    recipient: RecipientRow,
    config: RelayConfig,
) -> tuple[list[timedelta], bool]:
    """Return ``(schedule, repeats)`` for a specific message row.

    A row with a ``nudge_schedule_override`` uses that schedule (parsed with
    repeating-tail support).  A row without one falls back to the chat's ladder
    via :func:`nudge_ladder` and never repeats.

    On any parse failure the override is logged and we fall back to the chat's
    ladder — same defensive posture as :func:`nudge_ladder` itself.
    """
    override = row["nudge_schedule_override"] if "nudge_schedule_override" in row.keys() else None
    if override:
        try:
            schedule, repeats = parse_nudge_schedule_with_repeat(
                override, max(1, int(config.nudge_message_max))
            )
            return schedule, repeats
        except ValueError:
            logger.warning(
                "reaper: unparseable nudge_schedule_override %r for row %s;"
                " falling back to chat ladder",
                override,
                int(row["id"]),
            )
    return nudge_ladder(recipient, config), False


def _compute_next_nudge_due(
    now: datetime,
    schedule: list[timedelta],
    repeats: bool,
    nudge_count: int,
    tz: str | None,
    windows: list[Window] | None,
) -> datetime | None:
    """When the ``nudge_count``-th nudge falls due, with repeating-tail support.

    Returns ``None`` when the schedule is exhausted (and ``repeats`` is
    ``False``) or the window config is never-active.

    When ``repeats`` is ``True`` and ``nudge_count >= len(schedule)``, the last
    rung is used again — so a ``7d*`` ladder sends every 7 active days forever.
    """
    if not schedule:
        return None
    if nudge_count < len(schedule):
        interval = schedule[nudge_count]
    elif repeats:
        interval = schedule[-1]
    else:
        return None
    return advance_active(now, interval, tz, windows)


def nudge_text(payload: dict, *, extra: int) -> str:
    """The nudge body: a short recall line, plus ``+N more`` when it speaks for
    several rows (brd §5.3). Never a copy of the prompt — the reply-quote
    already shows it — and never a keyboard: the buttons live on the original,
    one tap away through the quote.
    """
    snippet = ""
    for line in strip_tag(str(payload.get("text") or "")).splitlines():
        cleaned = _HTML_TAG_RE.sub("", line).strip()
        if cleaned:
            snippet = cleaned
            break
    if len(snippet) > _NUDGE_SNIPPET_LIMIT:
        snippet = (
            _PARTIAL_ENTITY_RE.sub("", snippet[:_NUDGE_SNIPPET_LIMIT].rstrip())
            + "…"
        )
    body = f"{_NUDGE_HEAD}{_NUDGE_SEP}{snippet}" if snippet else _NUDGE_HEAD
    if extra > 0:
        body += f"\n\n+{extra} more {TAG}"
    return body


# The escalated-copy banner (57-01, brd D4). One line prepended to the child's
# body at escalation-send time — and to the losing copy's cancel edit — and
# nowhere else: ``render_body`` is shared with nudges and edits and must stay
# banner-free (P0-4), so the banner is derived fresh from the stored payload on
# every use and is never persisted into it (no stacking, no double banner).
_ESC_BANNER_TAIL = (
    "this is an escalated copy. The original is still live in its own chat;"
    " the first answer wins, and you can decide instead."
)


def humanize_duration(seconds: int) -> str:
    """A duration in seconds as a compact human string — ``24h``, ``48h``,
    ``90m``, ``45s`` — never the raw number (brd D4: ``24h``, never ``86400``).

    Hours win over days on purpose: the banner names the configured
    ``escalate_after`` the way the operator wrote it, and configured values are
    hours — ``86400`` reads ``24h``, not ``1d``.
    """
    seconds = int(seconds)
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def escalation_banner(payload: dict) -> str:
    """The one-line banner an escalated copy carries above its copied body.

    The duration is the payload's ``escalate_after_sec`` — the create path
    stores the request's model dump, so every row that has an ``escalate_at``
    carries the field; only a corrupt or hand-edited row can lose it, and there
    the banner degrades to a durationless form rather than invent a number.
    """
    try:
        seconds = int(payload.get("escalate_after_sec") or 0)
    except (TypeError, ValueError):
        seconds = 0
    head = (
        f"⏳ No answer in {humanize_duration(seconds)}"
        if seconds > 0
        else "⏳ No answer in time"
    )
    return f"{head} — {_ESC_BANNER_TAIL}"


def cancelled_copy_body(payload: dict) -> str:
    """The body a cancelled escalated copy shows: banner, then the untagged body.

    56 "not changed": the banner stays on a cancelled copy. The one definition
    for :func:`cancel_escalated_children`'s edit and the cleanup sweep's retry
    of it, so the two cannot drift. An empty body stays empty (no edit is made
    of it), rather than becoming a banner with nothing under it.
    """
    body = render_body(payload, "cancelled")
    if not body.strip():
        return body
    return f"{escalation_banner(payload)}\n\n{body}"


async def clear_render_dirty(conn, message_id: int, *, where: str) -> None:  # noqa: ANN001
    """Clear ``render_dirty`` once a terminal re-render has landed.

    A failure is logged, never raised: the flag left standing only costs one
    re-render by the cleanup sweep, which produces the same body.
    """

    def _clear() -> None:
        with conn:
            conn.execute(
                "UPDATE messages SET render_dirty = 0 WHERE id = ?", (message_id,)
            )

    try:
        await run_in_thread(_clear)
    except Exception:
        logger.exception(
            "%s: failed to clear render_dirty for message %s", where, message_id
        )


def edit_settles(exc: TelegramApiError) -> bool:
    """True when a refused terminal edit still leaves nothing to retry.

    "Not modified": the message already reads that way. "Can't be edited": a
    message sent under the force_reply prompt, which Telegram never lets a bot
    edit, so a retry by the sweep could only be refused again.
    """
    return is_not_modified(exc) or is_not_editable(exc)


async def delete_nudge(
    conn,  # sqlite3.Connection — typed loosely to avoid a circular import
    backend: TelegramBackend,
    *,
    message_id: int,
    chat_id: int,
    nudge_tg_message_id: int | None,
) -> None:
    """Delete a row's live nudge and clear the column **regardless**.

    Best-effort by contract (brd §5.7): a failed delete logs and continues. The
    column is cleared either way, so a stale id cannot pin a row into the
    cleanup sweep forever — the visible cost of a lost delete is one orphaned
    reminder in the chat, and retrying it every 30 s forever is worse.
    """
    if nudge_tg_message_id is None:
        return
    try:
        await backend.delete_message(
            chat_id=int(chat_id), telegram_message_id=int(nudge_tg_message_id)
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "nudge delete failed for message %s (nudge=%s, best-effort,"
            " continuing)",
            message_id,
            nudge_tg_message_id,
            exc_info=True,
        )

    def _clear() -> None:
        with conn:
            conn.execute(
                "UPDATE messages SET nudge_tg_message_id = NULL WHERE id = ?",
                (message_id,),
            )

    try:
        await run_in_thread(_clear)
    except Exception:
        logger.exception(
            "failed to clear nudge id for message %s (will retry next tick)",
            message_id,
        )


# --------------------------------------------------------------------------- #
# 57-08 — the force-reply confirmation, shared with ``app.py``. The eager       #
# terminal write (``_eager_terminal_edit``) and this module's cleanup sweep     #
# both ship the terminal write for a force-reply-class answered row through     #
# :func:`send_answered_confirmation`, so the two cannot drift (invariant 1:     #
# byte-identical compose, one guarded send). These live here because ``app.py`` #
# already imports this module; the reverse import would be a cycle.            #
# --------------------------------------------------------------------------- #

# The payload key holding the telegram message id of the confirmation reply
# sent for an answered force-reply-class row. It lives in ``payload_json``
# (no schema change, P0-5) and is recorded BEFORE ``render_dirty`` is cleared:
# a tick that finds the flag still set with an id present knows the send
# already landed and clears the flag without re-sending.
CONFIRMED_REPLY_KEY = "confirmed_reply_msg_id"


def confirmed_reply_msg_id(row) -> int | None:  # noqa: ANN001
    """The confirmation id recorded on *row*, or None when none is recorded."""
    value = payload_for(row).get(CONFIRMED_REPLY_KEY)
    return value if isinstance(value, int) and value > 0 else None


async def send_answered_confirmation(
    conn,  # sqlite3.Connection — typed loosely to avoid a circular import
    backend: TelegramBackend,
    *,
    row,  # sqlite3.Row — the answered row, read after the state flip
    text: str,
    message_id: int,
) -> str:
    """The terminal write for a force-reply-class answered row (57-08).

    Telegram refuses every ``editMessageText`` of a message it sent under the
    force_reply prompt (:func:`telegram_backend.is_not_editable`) — a
    no-buttons question is exactly that, so the eager terminal edit burned
    itself against the refusal, left ``render_dirty`` standing, and the
    sweep's retry was refused in turn: the row sat answered while the chat
    kept ``#unanswered`` forever (operator report 2026-12-07, live row 10124).
    Instead, the answered compose — 57-03's body + ``✍️``/``✅`` line +
    provenance, composed by the caller through :func:`render.render_body_row`
    so every path ships byte-identical text (invariant 1) — is *sent* as a
    reply under the original message, the one entry point being
    ``send_reply`` (brd §2.10, the nudge engine's reply-quote affordance).

    **Budget (state.md invariant 3).** The send replaces the refused edit, so
    one terminal Telegram write per answer still holds; the invariant's letter
    becomes "one ``editMessageText`` **or** one confirmation send". A parent
    answered via an escalated copy is confirmed in the *parent's* chat, as a
    reply to the parent's message — ``row`` is the row that was answered.

    **Idempotence — accept-then-record.** After Telegram accepts the send,
    the confirmation's telegram message id is recorded into
    ``payload_json[CONFIRMED_REPLY_KEY]`` *before* the caller clears
    ``render_dirty``, and every caller checks that id before sending —
    twice: once on the caller's row snapshot (the cheap pre-filter) and
    once on a fresh re-read of ``payload_json`` from the database
    immediately before the send (the authoritative check). The re-read
    closes the fetch-staleness window: a sweep tick that fetched the row
    while the eager write was mid-flight holds a snapshot with neither the
    id recorded nor the flag cleared, and on snapshot guards alone both
    actors would pass and both send; with the re-read, whichever path
    records first makes the other's pre-send re-read see the id, and the
    latecomer sends nothing. A tick that finds the flag still set with a
    confirmation already recorded — the accept-then-clear-failed window:
    the send landed, the flag clear did not — therefore sends nothing and
    merely clears the flag; the window cannot double-send. Recording is
    best-effort: a failure there loses only the dedup bookkeeping, never
    the chat's confirmation, and the flag clear that follows retires the
    row either way (a re-read that itself fails is contained the same way:
    logged, then the send proceeds — gating the chat's confirmation on a
    guard that could not read would trade the window for silence). The
    residual hole — the process dying between the send's accept and this
    UPDATE, one statement wide — is the same at-least-once window every
    other send in the relay already carries; a pre-send claim would trade
    it for a permanent silence, which is the very defect this repairs.

    Returns ``"already"`` (a confirmation is recorded — the caller clears the
    flag, nothing was sent), ``"sent"`` (the send landed, the id recorded),
    or ``"failed"`` (the send raised — the eager caller leaves
    ``render_dirty`` standing so the sweep re-ticks, exactly like a refused
    edit; the sweep caller clears it after its one best-effort attempt, as
    it does for a refused edit).
    """
    if confirmed_reply_msg_id(row) is not None:
        return "already"

    # The snapshot guard above is only the cheap pre-filter: *row* is the
    # caller's fetch, and a concurrently-armed path may have recorded the id
    # since — a sweep tick that fetched while the eager write was mid-flight
    # holds a snapshot with neither the id nor a cleared flag, and both
    # actors would pass the snapshot guard and both send. The authoritative
    # check re-reads the recorded id from the database immediately before
    # the send (the module's usual mid-function pattern: a read-only closure
    # through run_in_thread): whichever path lands first makes the other's
    # re-read see the id, and the latecomer sends nothing. A re-read that
    # itself fails is contained like every other bookkeeping step — logged,
    # then the send proceeds (see the docstring: gating the chat's
    # confirmation on a guard that could not read would trade the window
    # for silence).
    def _fresh_id() -> int | None:
        current = conn.execute(
            "SELECT payload_json FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        return confirmed_reply_msg_id(current) if current is not None else None

    try:
        if await run_in_thread(_fresh_id) is not None:
            return "already"
    except Exception:  # noqa: BLE001
        logger.exception(
            "failed to re-read %s for message %s before sending"
            " (sending anyway; the snapshot guard already passed)",
            CONFIRMED_REPLY_KEY,
            message_id,
        )

    try:
        sent_id = await backend.send_reply(
            chat_id=int(row["telegram_chat_id"]),
            text=text,
            reply_to_message_id=int(row["telegram_message_id"]),
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "confirmation reply failed for message %s"
            " (render_dirty left for the sweep)",
            message_id,
            exc_info=True,
        )
        return "failed"

    def _record() -> None:
        with conn:
            current = conn.execute(
                "SELECT payload_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            payload = payload_for(current) if current is not None else {}
            payload[CONFIRMED_REPLY_KEY] = int(sent_id)
            conn.execute(
                "UPDATE messages SET payload_json = ? WHERE id = ?",
                (json.dumps(payload), message_id),
            )

    try:
        await run_in_thread(_record)
    except Exception:  # noqa: BLE001
        logger.exception(
            "failed to record %s for message %s (the send landed; the"
            " caller's flag clear retires the row either way)",
            CONFIRMED_REPLY_KEY,
            message_id,
        )
    return "sent"


async def cancel_escalated_children(
    conn,  # sqlite3.Connection — typed loosely to avoid a circular import
    backend: TelegramBackend,
    parent_id: int,
    *,
    final_text: str | None = None,
) -> None:
    """Cancel any open escalated copies of *parent_id*.

    With *final_text* each child's body becomes that text (stored untagged in
    its payload) instead of a re-render of the child's own text.

    Called when the parent is answered or expires so the duplicate(s) no longer
    show an active keyboard in the escalation chat.  Best-effort: a failed edit
    or nudge-delete does not block the caller's flow.

    Skips Telegram edits for children with ``telegram_message_id = 0`` (a send
    that was never completed), since there is no live Telegram message to edit.
    """

    def _fetch() -> list:
        return conn.execute(
            "SELECT * FROM messages WHERE parent_message_id = ? AND state = 'open'",
            (parent_id,),
        ).fetchall()

    children = await run_in_thread(_fetch)
    for child in children:
        child_id = int(child["id"])

        child_payload = payload_for(child)
        tg_msg_id = int(child["telegram_message_id"])
        # The copy shows the tag until the edit below lands, so the flip sets
        # ``render_dirty`` and only a landed edit clears it; a lost edit is
        # retried by the cleanup sweep. Never for a copy that was not sent
        # (``telegram_message_id = 0``): there is no message to edit.
        dirty = 1 if tg_msg_id > 0 and awaits_human(child_payload, "open") else 0
        if final_text is not None:
            child_payload["text"] = strip_tag(final_text)

        def _cancel_child(cid: int = child_id, flag: int = dirty) -> int:
            with conn:
                cur = conn.execute(
                    "UPDATE messages SET state = 'cancelled',"
                    " next_nudge_at = NULL, render_dirty = ?"
                    " WHERE id = ? AND state = 'open'",
                    (flag, cid),
                )
                if cur.rowcount and final_text is not None:
                    conn.execute(
                        "UPDATE messages SET payload_json = ? WHERE id = ?",
                        (json.dumps(child_payload), cid),
                    )
                return cur.rowcount

        try:
            flipped = await run_in_thread(_cancel_child)
        except Exception:
            logger.exception(
                "cancel_escalated_children: failed to cancel child %s", child_id
            )
            continue

        if tg_msg_id > 0:
            # Only edit Telegram messages that were actually sent.
            # Derived again from the stored payload, so this stays
            # byte-identical however often it runs (no stacking).
            body = cancelled_copy_body(child_payload)
            settled = not body.strip()
            if body.strip():
                try:
                    await backend.edit_message(
                        chat_id=int(child["telegram_chat_id"]),
                        telegram_message_id=tg_msg_id,
                        text=body,
                        keyboard=None,
                    )
                    settled = True
                except TelegramApiError as exc:
                    if edit_settles(exc):
                        settled = True
                    else:
                        logger.warning(
                            "cancel_escalated_children: edit failed for child %s (%s)"
                            " (render_dirty left for the sweep)",
                            child_id,
                            exc.description,
                        )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "cancel_escalated_children: edit failed for child %s"
                        " (render_dirty left for the sweep)",
                        child_id,
                        exc_info=True,
                    )
            # Only the call that flipped the copy owns its flag.
            if flipped and dirty and settled:
                await clear_render_dirty(
                    conn, child_id, where="cancel_escalated_children"
                )

            await delete_nudge(
                conn,
                backend,
                message_id=child_id,
                chat_id=int(child["telegram_chat_id"]),
                nudge_tg_message_id=child["nudge_tg_message_id"],
            )

        logger.info(
            "cancel_escalated_children: cancelled child %s (parent=%s)",
            child_id,
            parent_id,
        )


async def reaper_tick(
    conn,  # sqlite3.Connection — typed loosely to avoid a circular import
    backend: TelegramBackend,
    waiters: WaiterRegistry,
    config: RelayConfig | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """Run one reaper pass.

    Separated from the loop so tests can call it directly (inline tick pattern)
    without needing to manage asyncio tasks or sleep intervals.

    ``config`` supplies the nudge knobs and comes from ``app.state.config`` —
    the single source of truth for ``nudge_default_schedule`` and ``nudge_max``
    (state.md, 19-02). Without it the **nudge pass is skipped**: inventing the
    server's defaults locally is exactly the duplication that note forbids, and
    a caller that wants nudges has a config to hand. Expiry and the cleanup
    sweep need no config and always run.

    ``now`` exists for tests that need a specific wall-clock instant (an
    availability window that has closed); production passes nothing.
    """
    now_dt = now or _utcnow()
    now_iso = now_dt.isoformat()

    # ------------------------------------------------------------------ #
    # 1. Expire open messages whose expires_at is in the past.            #
    # ------------------------------------------------------------------ #

    def _fetch_expired() -> list:
        """Return all open messages that have passed their expiry deadline.

        ``payload_json`` rides along in the same query because the text edit
        below needs the canonical body: this pass holds the shared connection
        lock and can cover dozens of rows, so a per-row re-read would be exactly
        the wrong shape.
        """
        return conn.execute(
            "SELECT id, telegram_chat_id, telegram_message_id, payload_json,"
            " nudge_tg_message_id"
            " FROM messages"
            " WHERE state = 'open' AND expires_at < ?",
            (now_iso,),
        ).fetchall()

    try:
        expired_rows = await run_in_thread(_fetch_expired)
    except Exception:
        logger.exception("reaper: failed to query expired messages")
        return  # don't proceed if we can't even read the DB

    for row in expired_rows:
        message_id = row["id"]
        chat_id = row["telegram_chat_id"]
        tg_message_id = row["telegram_message_id"]

        # Transition to 'expired' in the DB first so that the state is
        # durable even if the Telegram call fails.
        # ``next_nudge_at`` is cleared with the flip: every terminal transition
        # ends the ladder. ``render_dirty`` is set iff the message showed the
        # tag, and cleared below only once the untagged edit has landed, so an
        # edit lost to a passing failure is retried by the cleanup sweep.
        payload = payload_for(row)
        dirty = (
            1
            if int(tg_message_id or 0) > 0 and awaits_human(payload, "open")
            else 0
        )

        def _mark_expired(mid=message_id, flag: int = dirty) -> int:
            with conn:
                cur = conn.execute(
                    "UPDATE messages SET state = 'expired',"
                    " next_nudge_at = NULL, render_dirty = ?"
                    " WHERE id = ? AND state = 'open'",
                    (flag, mid),
                )
                return cur.rowcount

        try:
            updated = await run_in_thread(_mark_expired)
        except Exception:
            logger.exception(
                "reaper: failed to mark message %s as expired", message_id
            )
            continue  # try the next message

        if updated == 0:
            # Already transitioned (answered / cancelled / expired by another
            # concurrent path — very unlikely in a single-process setup but
            # handled for correctness).
            logger.debug(
                "reaper: message %s was already in a terminal state, skipping",
                message_id,
            )
            continue

        # Cancel any open escalated copies of this row so the escalation
        # chat no longer shows an active keyboard.  Best-effort — a failure
        # here must not block the expiry or the subsequent Telegram edits.
        try:
            await cancel_escalated_children(conn, backend, message_id)
        except Exception:
            logger.exception(
                "reaper: failed to cancel escalated children for message %s"
                " (best-effort, continuing)",
                message_id,
            )

        # Best-effort text re-render: the row is now 'expired', so the body
        # renders without the ``#unanswered`` tag. The state we pass is the one
        # we just wrote — rendering from a row that still said 'open' is how a
        # tag survives its own expiry. Rows with no stored body (legacy or
        # unreadable payloads) get the keyboard strip alone rather than an empty
        # edit Telegram would reject.
        body = render_body(payload, "expired")
        settled = not body.strip()
        if body.strip():
            try:
                await backend.edit_message(
                    chat_id=chat_id,
                    telegram_message_id=tg_message_id,
                    text=body,
                    keyboard=None,
                )
                settled = True
            except TelegramApiError as exc:
                # A body that already reads that way is the common correct case.
                if edit_settles(exc):
                    settled = True
                else:
                    logger.warning(
                        "reaper: text edit failed for message %s (%s)"
                        " (render_dirty left for the sweep)",
                        message_id,
                        exc.description,
                    )
            except Exception:
                logger.warning(
                    "reaper: text edit failed for message %s"
                    " (render_dirty left for the sweep)",
                    message_id,
                    exc_info=True,
                )
        if dirty and settled:
            await clear_render_dirty(conn, message_id, where="reaper")

        # Best-effort keyboard strip.
        try:
            await backend.edit_reply_markup(
                chat_id=chat_id,
                telegram_message_id=tg_message_id,
                keyboard=None,
            )
        except Exception:
            # Log and continue — keyboard strip is best-effort.  The message
            # is already expired in the DB; not stripping the keyboard is a
            # cosmetic issue only.
            logger.warning(
                "reaper: edit_reply_markup failed for message %s (best-effort, continuing)",
                message_id,
                exc_info=True,
            )

        # The row is terminal, so any nudge speaking for it must go with it
        # (brd §5.7). Fully best-effort — ``delete_nudge`` raises nothing, so an
        # unreachable chat cannot cost this row its expiry or hold up the next.
        await delete_nudge(
            conn,
            backend,
            message_id=message_id,
            chat_id=chat_id,
            nudge_tg_message_id=row["nudge_tg_message_id"],
        )

        # Wake any long-polling waiters so they can return state=expired
        # immediately instead of waiting for their poll timeout.
        waiters.notify(message_id)

        # Evict the event from the registry: the message is terminal and no
        # further notifications are expected.  Without eviction the defaultdict
        # would accumulate one Event per expired message indefinitely.
        waiters.clear(message_id)

        logger.info("reaper: expired message %s (chat=%s)", message_id, chat_id)

    # ------------------------------------------------------------------ #
    # 2. Cleanup sweep: rows that have LEFT 'open' still carrying a tag    #
    #    (render_dirty) or a nudge (nudge_tg_message_id).                  #
    # ------------------------------------------------------------------ #
    try:
        await _cleanup_sweep(conn, backend)
    except Exception:
        # Never let the sweep take the tick — the idempotency purge below and
        # the nudge pass are independent of it.
        logger.exception("reaper: cleanup sweep failed, continuing")

    # ------------------------------------------------------------------ #
    # 3. Nudge pass: open rows whose next_nudge_at has come due.           #
    # ------------------------------------------------------------------ #
    if config is not None:
        try:
            await _nudge_pass(conn, backend, config, now_dt, now_iso)
        except Exception:
            logger.exception("reaper: nudge pass failed, continuing")
    else:
        logger.debug("reaper: no config supplied, skipping the nudge pass")

    # ------------------------------------------------------------------ #
    # 4. Escalation pass: rows whose escalate_at has come due.             #
    # ------------------------------------------------------------------ #
    try:
        await _escalation_pass(conn, backend, now_dt, now_iso)
    except Exception:
        logger.exception("reaper: escalation pass failed, continuing")

    # ------------------------------------------------------------------ #
    # 5. Binding codes — no-op (see module docstring).                    #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # 6. Delete idempotency keys older than 24 h.                         #
    # ------------------------------------------------------------------ #
    cutoff_iso = (now_dt - timedelta(hours=_IDEM_RETENTION_HOURS)).isoformat()

    def _purge_idem() -> int:
        with conn:
            cur = conn.execute(
                "DELETE FROM idempotency_keys WHERE created_at < ?",
                (cutoff_iso,),
            )
            return cur.rowcount

    try:
        deleted = await run_in_thread(_purge_idem)
        if deleted:
            logger.info("reaper: purged %d old idempotency key(s)", deleted)
    except Exception:
        logger.exception("reaper: failed to purge old idempotency keys")


async def _cleanup_sweep(conn, backend: TelegramBackend) -> None:  # noqa: ANN001
    """Pass 2 — the backstop for the terminal path that reaches Telegram not at
    all (``_record_answer``, brd §2.2's fifth row; state.md 2026-08-16).

    Both halves select on rows that have **left** ``open``, which no other sweep
    in the codebase looks at:

    * ``render_dirty = 1`` → re-render from the canonical payload and ship
      the terminal write. The row is terminal, so :func:`render.render_body`
      emits no tag, and an *answered* row composes its answer line (and
      optional provenance) from the row's own ``answer_json`` — the same
      render the eager terminal write produces, so the net catches exactly
      what the eager path would have shipped (epic 57, architecture §2).
      For a row carrying an inline keyboard the write is an edit (which also
      drops the keyboard, correct for a row nobody can answer any more and
      matching what expiry and cancel do); for a *force-reply-class* row
      (:func:`render.is_force_reply_row` — a no-buttons question, whose
      message Telegram refuses to edit at all) the write is the guarded
      confirmation reply of :func:`send_answered_confirmation`, the same
      branch the eager path takes (57-08).
    * ``nudge_tg_message_id IS NOT NULL`` → delete the nudge. No flag needed;
      the id is its own predicate.

    In the normal case this pass finds nothing: the webhook's eager terminal
    edit performs the render inside the request that flips the row and clears
    the flag when Telegram accepts (epic 57, architecture §3), and since 57-05
    no client PATCHes terminal text at all. **The sweep is a net, not the
    mechanism** — its only job is the case where the eager edit never landed:
    Telegram rejected it, the relay restarted mid-request, the row predates the
    deploy.
    """

    def _fetch_stale() -> list:
        return conn.execute(
            "SELECT id, telegram_chat_id, telegram_message_id, payload_json,"
            " answer_json, state, render_dirty, nudge_tg_message_id,"
            " parent_message_id"
            " FROM messages"
            " WHERE state != 'open'"
            "   AND (render_dirty = 1 OR nudge_tg_message_id IS NOT NULL)"
        ).fetchall()

    rows = await run_in_thread(_fetch_stale)
    if not rows:
        return

    for row in rows:
        message_id = int(row["id"])
        chat_id = int(row["telegram_chat_id"])

        if row["render_dirty"]:
            # One renderer for every terminal re-render: an answered row gets
            # body + answer line + provenance here, a cancelled/expired row
            # its plain untagged body — exactly what the row's state says. A
            # cancelled escalated copy keeps its banner, as its cancel edit
            # wrote it (:func:`cancelled_copy_body`).
            if row["state"] == "cancelled" and row["parent_message_id"] is not None:
                body = cancelled_copy_body(payload_for(row))
            else:
                body = render_body_row(row)
            # Set when the edit failed for a passing reason (the connection,
            # a rate limit, a Telegram server error): the flag stays and the
            # next tick tries again.
            keep_flag = False
            if row["state"] == "answered" and is_force_reply_row(row):
                # 57-08: a force-reply-sent message refuses every edit, so
                # this class's net is the guarded confirmation REPLY — the
                # same send the eager path uses, id-recorded and id-guarded.
                # A tick finding the confirmation already recorded (the
                # accept-then-clear-failed window) sends nothing; the
                # flag clear below retires the row.
                if body.strip():
                    await send_answered_confirmation(
                        conn, backend, row=row, text=body, message_id=message_id
                    )
            # A row with no readable body gets no edit — an empty
            # ``editMessageText`` is a guaranteed Telegram rejection — and
            # neither does a row whose send never recorded a Telegram id.
            elif body.strip() and int(row["telegram_message_id"] or 0) > 0:
                try:
                    await backend.edit_message(
                        chat_id=chat_id,
                        telegram_message_id=int(row["telegram_message_id"]),
                        text=body,
                        keyboard=None,
                    )
                except TelegramApiError as exc:
                    # A late PATCH racing the sweep leaves the body already
                    # reading this way — the expected outcome, not a fault.
                    if not is_not_modified(exc):
                        keep_flag = is_transient(exc)
                        logger.warning(
                            "reaper: cleanup edit failed for message %s (%s)%s",
                            message_id,
                            exc.description,
                            " (retrying next tick)"
                            if keep_flag
                            else " (best-effort, continuing)",
                        )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "reaper: cleanup edit failed for message %s"
                        " (best-effort, continuing)",
                        message_id,
                        exc_info=True,
                    )

            # Cleared whatever the write's outcome (edit or confirmation send
            # alike) except a passing failure of the edit: a message that can
            # never be written again — deleted by the user, or
            # force-reply-class and refused — must not be retried every 30 s
            # for the rest of the process's life. A lost connection, a rate
            # limit or a Telegram server error says nothing about the message,
            # and clearing on it is how a closed question kept its tag (live
            # row 10593).
            if not keep_flag:
                await clear_render_dirty(conn, message_id, where="reaper")

        await delete_nudge(
            conn,
            backend,
            message_id=message_id,
            chat_id=chat_id,
            nudge_tg_message_id=row["nudge_tg_message_id"],
        )


def _coalesce_chat(rows: list) -> tuple[object, int, list]:
    """Pick one nudge target for a chat and fold the rest into a count.

    ``rows`` are that chat's due rows, oldest first. Two keys (brd §5.3):

    * **within a ``group_id``** — an AskUserQuestion spanning several messages
      is one target, represented by its **first** member, never one nudge per
      question;
    * **within the chat** — the oldest target wins the nudge and every other
      target becomes part of ``+N more``.

    ``N`` counts distinct *targets*, not rows, for the same reason
    ``_distinct_open_targets`` does in ``app.py``: a group of four is one thing
    waiting on you. Returns ``(target_row, extra_targets, folded_rows)`` where
    ``folded_rows`` is every row but the target — including the target's own
    group siblings, which own nothing and only get their due time pushed
    (invariant 6).
    """
    representatives: dict[object, object] = {}
    for row in rows:
        gid = payload_for(row).get("group_id")
        key = gid if gid is not None else ("msg", int(row["id"]))
        # Rows arrive oldest-first, so the first one seen for a key is both the
        # group's first member and the oldest of its targets.
        representatives.setdefault(key, row)
    reps = list(representatives.values())
    target = reps[0]
    folded = [r for r in rows if int(r["id"]) != int(target["id"])]
    return target, len(reps) - 1, folded


async def _set_due(conn, ids: list[int], when: datetime | None) -> None:  # noqa: ANN001
    """Set ``next_nudge_at`` on ``ids`` to ``when`` (NULL when ``when`` is None).

    A row that left ``open`` while this tick was working is forced to NULL
    whatever ``when`` says: every terminal transition retires the ladder, and a
    reschedule racing an answer must not put it back.
    """
    if not ids:
        return
    value = when.isoformat() if when is not None else None
    placeholders = ",".join("?" * len(ids))

    def _w() -> None:
        with conn:
            conn.execute(
                f"UPDATE messages SET next_nudge_at ="
                f"   CASE WHEN state = 'open' THEN ? ELSE NULL END"
                f" WHERE id IN ({placeholders})",
                [value, *ids],
            )

    try:
        await run_in_thread(_w)
    except Exception:
        logger.exception("reaper: failed to reschedule nudges for %s", ids)


async def _nudge_pass(
    conn,  # noqa: ANN001
    backend: TelegramBackend,
    config: RelayConfig,
    now_dt: datetime,
    now_iso: str,
) -> None:
    """Pass 3 — emit at most one nudge per chat for the rows that have come due.

    ``next_nudge_at IS NOT NULL`` is the gate that keeps an unconfigured relay
    exactly as it is today (invariant 4): with nudges off nothing is ever seeded,
    the SELECT below returns nothing, and the pass returns before it reads a
    recipient, resolves a window or writes a column.
    """

    def _fetch_due() -> list:
        return conn.execute(
            "SELECT id, telegram_chat_id, telegram_message_id, payload_json,"
            " created_at, nudge_count, nudge_tg_message_id, nudge_schedule_override"
            " FROM messages"
            " WHERE state = 'open' AND next_nudge_at IS NOT NULL"
            "   AND next_nudge_at < ?"
            " ORDER BY created_at, id",
            (now_iso,),
        ).fetchall()

    due = await run_in_thread(_fetch_due)
    if not due:
        return

    # Group by chat, preserving the oldest-first order inside each chat and
    # visiting chats in the order their oldest due row appears.
    by_chat: dict[int, list] = {}
    for row in due:
        by_chat.setdefault(int(row["telegram_chat_id"]), []).append(row)

    sends = 0
    for visited, (chat_id, chat_rows) in enumerate(by_chat.items()):
        if sends >= _MAX_NUDGE_SENDS_PER_TICK:
            logger.warning(
                "reaper: hit the per-tick nudge ceiling (%d); %d chat(s) keep"
                " their due times and are picked up next tick",
                _MAX_NUDGE_SENDS_PER_TICK,
                len(by_chat) - visited,
            )
            break

        # Availability is resolved once per chat, not once per row (brd §6).
        recipient = await run_in_thread(load_recipient, conn, chat_id)

        if not recipient.nudge_enabled:
            # ``/nudge off`` is authoritative for rows without their own ladder.
            # Rows with ``nudge_schedule_override`` carry their own policy and
            # nudge regardless of the chat-level flag — this is the one place a
            # message legitimately overrides the human's preference (brd §2.4,
            # invariant 9).
            non_override = [r for r in chat_rows if not r["nudge_schedule_override"]]
            if non_override:
                logger.info(
                    "reaper: chat %s has nudges off; clearing %d non-override row(s)",
                    chat_id,
                    len(non_override),
                )
                await _set_due(conn, [int(r["id"]) for r in non_override], None)
            chat_rows = [r for r in chat_rows if r["nudge_schedule_override"]]
            if not chat_rows:
                continue

        windows = recipient_windows(recipient)

        # Per-row schedule: a row with nudge_schedule_override uses it
        # (with repeating-tail support); a row without uses the chat's ladder.
        # "Capped" means the schedule is exhausted and the tail does not repeat.
        def _row_is_capped(r) -> bool:
            sched, repeating = _row_nudge_schedule(r, recipient, config)
            if repeating:
                return False
            return int(r["nudge_count"]) >= len(sched)

        capped = [r for r in chat_rows if _row_is_capped(r)]
        if capped:
            await _set_due(conn, [int(r["id"]) for r in capped], None)
        chat_rows = [r for r in chat_rows if not _row_is_capped(r)]
        if not chat_rows:
            continue

        # Defensive eligibility re-check (brd §4.1, invariant 7 — secondary fix
        # 19-08).  The create-time seed path filters through awaits_human; the
        # backfill now does too; but a future writer that bypasses both could
        # still set next_nudge_at on an ineligible row.  Re-checking here is
        # nearly free (payload_json is already fetched) and keeps the ladder
        # from emitting a spurious nudge at 03:00.  A bad seed is visible in
        # the logs rather than silent.  This reuses render.awaits_human — it is
        # not a second definition (invariant 7).
        # _fetch_due's WHERE clause guarantees state='open'; pass it directly
        # rather than reading it from the row (it is not in the SELECT list).
        ineligible = [r for r in chat_rows if not awaits_human(payload_for(r), "open")]
        if ineligible:
            for r in ineligible:
                logger.warning(
                    "reaper: row %s is seeded (next_nudge_at set) but does not"
                    " await a human (kind=%r state='open') — clearing"
                    " next_nudge_at to prevent a spurious nudge",
                    int(r["id"]),
                    payload_for(r).get("kind"),
                )
            await _set_due(conn, [int(r["id"]) for r in ineligible], None)
            chat_rows = [r for r in chat_rows if awaits_human(payload_for(r), "open")]
            if not chat_rows:
                continue

        if not is_active(now_dt, recipient.tz, windows):
            # Outside the recipient's hours: emit nothing and push every due row
            # to the next window start. ``None`` means the windows can never be
            # active (19-01), so the ladder is retired rather than retried.
            resume = next_active_start(now_dt, recipient.tz, windows)
            await _set_due(conn, [int(r["id"]) for r in chat_rows], resume)
            logger.info(
                "reaper: chat %s is outside its hours; %d due row(s) pushed to %s",
                chat_id,
                len(chat_rows),
                resume.isoformat() if resume else "never (no active window)",
            )
            continue

        target, extra, folded = _coalesce_chat(chat_rows)
        target_id = int(target["id"])

        # One live nudge per target (brd §5.4): the predecessor goes before the
        # replacement is sent, so a long-pending prompt never grows a column of
        # identical reminders.
        await delete_nudge(
            conn,
            backend,
            message_id=target_id,
            chat_id=chat_id,
            nudge_tg_message_id=target["nudge_tg_message_id"],
        )

        new_nudge_id: int | None = None
        try:
            new_nudge_id = await backend.send_reply(
                chat_id=chat_id,
                text=nudge_text(payload_for(target), extra=extra),
                reply_to_message_id=int(target["telegram_message_id"]),
            )
            sends += 1
        except TelegramForbidden as exc:
            # Terminal, not transient: the bot was blocked or removed. Every
            # other path in app.py answers this by unbinding, but this one has
            # no request to fail and deliberately does **not** unbind — a
            # background sweep silently disconnecting a machine whose user
            # merely archived the chat is the worse failure. Stop nudging that
            # chat and log loudly instead (19-04 implementation notes).
            logger.error(
                "reaper: Telegram forbids messages to chat %s (%s) — clearing"
                " next_nudge_at for its open rows; the binding is left intact"
                " deliberately, re-run /nudge on once the chat is reachable",
                chat_id,
                exc.description or "forbidden",
            )
            await _clear_due_for_chat(conn, chat_id)
            continue
        except Exception:  # noqa: BLE001
            # Best-effort: log and carry on to the schedule bump below, so a
            # chat that keeps failing walks its ladder to the cap and falls
            # silent rather than being retried every 30 s forever.
            logger.warning(
                "reaper: nudge send failed for message %s (best-effort,"
                " continuing)",
                target_id,
                exc_info=True,
            )

        new_count = int(target["nudge_count"]) + 1
        target_sched, target_repeating = _row_nudge_schedule(target, recipient, config)
        target_due = _compute_next_nudge_due(
            now_dt, target_sched, target_repeating, new_count, recipient.tz, windows
        )

        # The nudge id is stored **unconditionally** while the ladder only
        # advances on a still-open row: if the target was answered while we were
        # sending, a guarded UPDATE would drop the id on the floor and leave the
        # nudge in the chat with nothing pointing at it. Recorded, the cleanup
        # sweep deletes it on the very next tick.
        def _record(
            mid: int = target_id,
            count: int = new_count,
            due_iso: str | None = (
                target_due.isoformat() if target_due is not None else None
            ),
            nudge_id: int | None = new_nudge_id,
        ) -> None:
            with conn:
                conn.execute(
                    "UPDATE messages SET nudge_tg_message_id = ?,"
                    " nudge_count ="
                    "   CASE WHEN state = 'open' THEN ? ELSE nudge_count END,"
                    " next_nudge_at ="
                    "   CASE WHEN state = 'open' THEN ? ELSE NULL END"
                    " WHERE id = ?",
                    (nudge_id, count, due_iso, mid),
                )

        try:
            await run_in_thread(_record)
        except Exception:
            logger.exception(
                "reaper: failed to record nudge state for message %s", target_id
            )

        # Folded rows own nothing (invariant 6) — they keep their nudge_count and
        # simply re-arm the same rung, which is what holds the chat to one nudge
        # per rung instead of one per row on the following tick.
        for row in folded:
            f_sched, f_repeating = _row_nudge_schedule(row, recipient, config)
            row_due = _compute_next_nudge_due(
                now_dt, f_sched, f_repeating, int(row["nudge_count"]), recipient.tz, windows
            )
            await _set_due(conn, [int(row["id"])], row_due)

        target_sched_len = len(target_sched) if not target_repeating else -1
        logger.info(
            "reaper: nudged message %s in chat %s (nudge %d/%s, +%d more)",
            target_id,
            chat_id,
            new_count,
            "∞" if target_repeating else str(target_sched_len),
            extra,
        )


async def _escalation_pass(
    conn,  # noqa: ANN001
    backend: TelegramBackend,
    now_dt: datetime,
    now_iso: str,
) -> None:
    """Pass 4 — send a duplicate to the escalation target for open rows whose
    ``escalate_at`` has come due.

    Each escalated copy is a new messages row with ``installation_id`` equal to
    the original's installation (so the other installation's feed never sees it
    as its own answered row) and ``parent_message_id`` pointing back to the
    original (so the webhook can attribute an answer from either copy to the
    original message id — architecture §2.3, brd §2.3).

    ``escalate_at`` is cleared on the parent **only after** a successful send so
    that a transient failure leaves the row eligible for retry on the next tick
    (brd D10: a failed thing is kept, retried and surfaced, never dropped).
    Idempotency is provided by an existence check on the child row: if a child
    with a non-zero ``telegram_message_id`` already exists the send is skipped
    and only the deadline is cleared.  A child with ``telegram_message_id = 0``
    (send previously failed before the DB commit) is reused and its send is
    retried rather than inserting a second child.
    """

    def _fetch_due() -> list:
        return conn.execute(
            "SELECT id, installation_id, telegram_chat_id, telegram_message_id,"
            " kind, payload_json, escalate_to_token_hash"
            " FROM messages"
            " WHERE state = 'open' AND escalate_at IS NOT NULL AND escalate_at < ?",
            (now_iso,),
        ).fetchall()

    due = await run_in_thread(_fetch_due)
    if not due:
        return

    for row in due:
        message_id = int(row["id"])

        # Idempotency guard: check whether a child row already exists for this
        # parent.  A child with tg_msg_id != 0 means the send already completed
        # — just clear escalate_at.  A child with tg_msg_id == 0 means a
        # previous attempt inserted the child but the send (or commit) failed —
        # reuse that row and retry rather than inserting a second child.
        def _find_child(mid: int = message_id):
            return conn.execute(
                "SELECT id, telegram_message_id FROM messages"
                " WHERE parent_message_id = ? AND state = 'open'",
                (mid,),
            ).fetchone()

        existing_child = await run_in_thread(_find_child)

        if existing_child is not None and int(existing_child["telegram_message_id"]) != 0:
            # Already sent successfully.  Clear the deadline and move on —
            # no second send will occur.
            def _clear_only(mid: int = message_id) -> None:
                with conn:
                    conn.execute(
                        "UPDATE messages SET escalate_at = NULL WHERE id = ?",
                        (mid,),
                    )

            try:
                await run_in_thread(_clear_only)
            except Exception:
                logger.exception(
                    "reaper: failed to clear escalate_at for already-sent"
                    " escalation of message %s",
                    message_id,
                )
            logger.info(
                "reaper: escalation for message %s already delivered"
                " (child=%s); clearing escalate_at",
                message_id,
                int(existing_child["id"]),
            )
            continue

        # Resolve the token hash to a bound installation.
        token_hash = row["escalate_to_token_hash"]

        def _lookup(th: str = token_hash):
            return conn.execute(
                "SELECT id, telegram_chat_id FROM installations"
                " WHERE token_hash = ? AND revoked_at IS NULL"
                " AND telegram_chat_id IS NOT NULL",
                (th,),
            ).fetchone()

        target_inst = await run_in_thread(_lookup)
        if target_inst is None:
            logger.warning(
                "reaper: escalation target for message %s has no bound"
                " installation (token_hash=%s…); skipping",
                message_id,
                (token_hash or "")[:8],
            )
            continue

        target_chat_id = int(target_inst["telegram_chat_id"])
        target_inst_id = int(target_inst["id"])

        if target_chat_id == int(row["telegram_chat_id"]):
            # A copy into the same chat adds only a second keyboard (51-02).
            # Covers rows stored before same-chat escalation was suppressed
            # at send time. next_nudge_at is deliberately untouched.
            def _clear_same_chat(mid: int = message_id) -> None:
                with conn:
                    conn.execute(
                        "UPDATE messages SET escalate_at = NULL WHERE id = ?",
                        (mid,),
                    )

            try:
                await run_in_thread(_clear_same_chat)
            except Exception:
                logger.exception(
                    "reaper: failed to clear same-chat escalate_at for"
                    " message %s",
                    message_id,
                )
            logger.info(
                "reaper: escalation target for message %s is the same chat"
                " (%s); cleared escalate_at, no copy sent",
                message_id,
                target_chat_id,
            )
            continue

        # Use render_body on the stored payload — never re-render from a
        # payload that may have changed since send time (task §3).
        original_payload = payload_for(row)
        body_text = render_body(original_payload, "open")
        if not body_text.strip():
            logger.warning(
                "reaper: escalation skipped for message %s (empty body)",
                message_id,
            )
            continue

        # D4 (57-01): the copy is self-describing. The banner is prepended
        # here and only here — render_body is shared with nudges and edits
        # and stays banner-free (P0-4) — and never stored, so no re-render
        # of this row can double it.
        body_text = f"{escalation_banner(original_payload)}\n\n{body_text}"
        keyboard = original_payload.get("keyboard")
        now_child_iso = now_dt.isoformat()

        if existing_child is not None:
            # Child row exists with tg_msg_id=0 — previous send failed.
            # Reuse the existing child id so there is never more than one
            # child row per parent escalation.
            child_id = int(existing_child["id"])
            logger.info(
                "reaper: retrying escalation for message %s using existing"
                " child %s (previous send failed)",
                message_id,
                child_id,
            )
        else:
            # No child yet.  Insert a placeholder row first so the keyboard
            # can be encoded with the child's relay id (callback data uses
            # the relay id, not the Telegram message id).
            def _insert_child(
                inst_id: int = int(row["installation_id"]),
                parent_id: int = message_id,
                pjson: str = row["payload_json"],
            ) -> int:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO messages("
                        "installation_id, telegram_chat_id, telegram_message_id,"
                        " kind, payload_json, state, created_at, expires_at,"
                        " parent_message_id)"
                        " VALUES (?, ?, 0, ?, ?, 'open', ?, ?, ?)",
                        (
                            inst_id,
                            target_chat_id,
                            row["kind"],
                            pjson,
                            now_child_iso,
                            NEVER_EXPIRES,
                            parent_id,
                        ),
                    )
                    return int(cur.lastrowid)

            try:
                child_id = await run_in_thread(_insert_child)
            except Exception:
                logger.exception(
                    "reaper: failed to insert escalated child for message %s",
                    message_id,
                )
                continue

        # Send the duplicate to the target chat with the child's relay id
        # encoded in the keyboard callback data so taps route to the child row.
        try:
            tg_msg_id = await backend.send_message(
                chat_id=target_chat_id,
                text=body_text,
                keyboard=keyboard,
                reply_required=False,
                message_id=child_id,
                force_reply=False,
            )
        except Exception:
            logger.warning(
                "reaper: escalation send FAILED for message %s (child=%s,"
                " target_inst=%s, chat=%s); escalate_at left set for retry"
                " on next tick",
                message_id,
                child_id,
                target_inst_id,
                target_chat_id,
                exc_info=True,
            )
            continue

        # Send succeeded.  Update the child's tg_msg_id and clear the parent's
        # escalate_at in a single transaction — if we crash between send and
        # this commit, tg_msg_id stays 0 and the next tick retries the send
        # (one extra Telegram message possible only on a crash); once this
        # commits, the existence check above suppresses any further attempt.
        def _commit_success(
            cid: int = child_id,
            tgid: int = tg_msg_id,
            mid: int = message_id,
        ) -> None:
            with conn:
                conn.execute(
                    "UPDATE messages SET telegram_message_id = ? WHERE id = ?",
                    (tgid, cid),
                )
                conn.execute(
                    "UPDATE messages SET escalate_at = NULL WHERE id = ?",
                    (mid,),
                )

        try:
            await run_in_thread(_commit_success)
        except Exception:
            logger.exception(
                "reaper: failed to commit escalation success for message %s"
                " (child=%s); escalate_at left set — next tick will retry"
                " but send already delivered",
                message_id,
                child_id,
            )

        logger.info(
            "reaper: escalated message %s → child %s in chat %s (tg_msg=%s)",
            message_id,
            child_id,
            target_chat_id,
            tg_msg_id,
        )


async def _clear_due_for_chat(conn, chat_id: int) -> None:  # noqa: ANN001
    """Retire the ladder for every open row in a chat we cannot talk to."""

    def _w() -> int:
        with conn:
            cur = conn.execute(
                "UPDATE messages SET next_nudge_at = NULL"
                " WHERE telegram_chat_id = ? AND state = 'open'"
                " AND next_nudge_at IS NOT NULL",
                (chat_id,),
            )
            return cur.rowcount

    try:
        cleared = await run_in_thread(_w)
        logger.warning(
            "reaper: cleared next_nudge_at on %d open row(s) in chat %s",
            cleared,
            chat_id,
        )
    except Exception:
        logger.exception(
            "reaper: failed to clear next_nudge_at for chat %s", chat_id
        )


async def reaper_loop(app, interval: float = 30.0) -> None:  # noqa: ANN001
    """Async background task — run ``reaper_tick`` every ``interval`` seconds.

    Designed to be started as an ``asyncio.Task`` from the FastAPI lifespan and
    cancelled on shutdown (``asyncio.CancelledError`` propagates cleanly out of
    ``asyncio.sleep``).

    ``interval`` defaults to 30 s and can be overridden via
    ``app.state.config.reaper_interval`` if that attribute exists (added to
    ``RelayConfig`` as an optional field; falls back to the argument default so
    callers that don't set it are unaffected).
    """
    effective_interval = interval
    try:
        cfg_interval = getattr(app.state.config, "reaper_interval", None)
        if cfg_interval is not None:
            effective_interval = float(cfg_interval)
    except Exception:  # noqa: BLE001
        logger.warning("reaper: failed to read reaper_interval from config; using default", exc_info=True)

    logger.info("reaper: loop started (interval=%.1fs)", effective_interval)
    try:
        while True:
            # Sleep first so that a very short-lived app (tests, quick restart)
            # doesn't pay the cost of a tick before the event loop has fully
            # warmed up and also so cancellation during the sleep is clean —
            # no in-flight DB or backend calls need to be aborted.
            await asyncio.sleep(effective_interval)
            try:
                await reaper_tick(
                    conn=app.state.db,
                    backend=app.state.backend,
                    waiters=app.state.waiters,
                    # The nudge knobs live on RelayConfig and nowhere else
                    # (state.md, 19-02) — read the app's config, never a fresh
                    # one, or an operator's overrides are silently ignored.
                    config=getattr(app.state, "config", None),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # An unexpected error in a tick must not crash the loop.
                logger.exception("reaper: unexpected error in tick, continuing")
    except asyncio.CancelledError:
        logger.info("reaper: loop cancelled (shutdown)")
        raise
