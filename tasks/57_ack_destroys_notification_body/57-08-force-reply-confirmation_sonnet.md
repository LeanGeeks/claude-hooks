# 57-08 — Relay: terminal feedback for the force-reply arm

**Status:** todo · **Depends on:** 57-04 (landed `02dec42`) · **Touches:** `relay-server/` only

Follow-up defect found in the wild after the 57-06 deploy (operator report, 2026-12-07).

## Evidence

Relay message **10124** (hyppie-flow Q-669, chat 368002897): sent with the force_reply
prompt (a question with no buttons), answered by text reply 2026-12-05T17:17Z. The
answer is in the DB and was applied to the repo queue — but the Telegram bubble still
shows `#unanswered` and "Reply to this message with your answer", forever. Verified
live 2026-12-07T14:14Z: `render_dirty=1` on the row → sweep's cleanup edit → Telegram
400 "message can't be edited" → best-effort flag clear, no retry, no feedback.
Historical blast radius: two answered rows total (8826, 10124); 10124 was manually
confirmed today via a hand-sent reply (telegram msg 11974), which proves the remedy.

## Root cause (corrected chain)

1. A question with **no buttons** is sent with `force_reply` markup (app.py ~:782:
   `force_reply=body.kind != "notification"`; the reply markup is force_reply exactly
   when there is no inline keyboard). The payload records `kind` and `keyboard`
   (null/absent for this class) — there is no `force_reply` payload key.
2. Platform rule (already encoded in the test fake's `_refuse_edit_of_force_reply`):
   the Bot API refuses **every** edit of a force-reply-sent message.
3. 57-04's eager terminal edit does NOT skip these rows — `render_dirty` is set
   (`awaits_human`), so the predicate fires, the edit is platform-refused, the flag
   stays; the sweep retries, is refused again, and its best-effort failure handling
   clears the flag. Net: the row is answered, the chat never shows it. (The 57-04
   review's accepted-LOW saw the two doomed calls but not this consequence.)
4. The live checks (10263/10265/10266) exercised the keyboard arms; the reply-only arm
   is the untested one.

## Scope

1. **Confirmation reply instead of a doomed edit.** In the terminal-write path, when
   the answered row is a no-keyboard question (the force_reply class), send the
   answered compose — the same 57-03 render: body + `✍️ <text>` (+ provenance when
   present) — as a **confirmation reply** via the send-reply entry point (brd §2.10),
   as a reply to the original message, instead of calling `editMessageText`. Skip the
   doomed edit entirely for this class (the class is knowable from the row before any
   Telegram call: no keyboard in the payload).
2. **One terminal write per answer, still.** The send replaces the refused edit — the
   budget invariant (state.md invariant 3) keeps its spirit; document the letter
   deviation ("one edit" → "one edit or one confirmation send") in the code comment
   and in state.md when this lands.
3. **Idempotence across eager path, sweep, and partial failure.** Record the sent
   confirmation's telegram message id in the row's payload (e.g.
   `confirmed_reply_msg_id`) in the same UPDATE that clears `render_dirty` (or before
   it — accept-then-record; pick the ordering that cannot double-send and say which in
   the report). Both the eager path and the sweep check that id before sending: a tick
   that finds `render_dirty=1` with a confirmation already recorded clears the flag
   and sends nothing (the accept-then-clear-failed window must not duplicate).
4. **The sweep's net covers this class**: `_cleanup_sweep` uses the same
   branch — force_reply-class row → confirmation send (guarded), not an edit. Keep the
   sweep change minimal; if a shared small helper keeps eager and sweep identical,
   prefer it (invariant 1 — byte-identical compose regardless of path).
5. **Parent-attributed case**: a no-buttons parent answered via an escalated copy (or
   direct reply) gets its confirmation reply in the **parent's** chat, as a reply to
   the parent's message; `_cancel_escalated_children` ordering unchanged.
6. **Tests** (extend the eager/sweep suites; the fake already refuses force-reply
   edits — `_refuse_edit_of_force_reply`):
   - a typed reply on a no-buttons question sends exactly ONE reply with the full
     answered compose (body + `✍️` + provenance), performs NO edit call, and clears
     `render_dirty`; the confirmation id lands in the payload;
   - a forced send failure: flag stays; the next sweep sends once, records the id,
     clears the flag;
   - the accept-then-clear-failed window (simulate: send accepted, flag still set):
     the next tick sends nothing, clears the flag;
   - a second answer/tap on the terminal row: no send, toast path unchanged;
   - keyboard rows (button/ack) behave exactly as before (57-04's tests untouched and
     green);
   - the parent-attributed no-buttons case confirms in the parent's chat and cancels
     children in the existing order;
   - `is_not_modified`/edit paths untouched for the keyboard class (regression).

## Constraints

- Relay-side only; no client changes; no schema change (the confirmation id lives in
  `payload_json`, which PATCH-of-record already writes freely).
- The grouped flow (D8) and the cancel path's existing "message can't be edited is
  success" handling are untouched.
- Relay suite green (baseline 492), counts recorded. **No deploy** — the orchestrator
  redeploys with operator consent after review (57-06 procedure).

## Out of scope

- Backfill of the two historical rows (8826; 10124 — already manually confirmed via
  msg 11974): a one-off the orchestrator may run at deploy time; not agent work.
- Idle notifications (`kind="notification"` without ack) — they are editable; nothing
  to do.

## Done when

- A text answer on a force-reply question produces visible terminal feedback — body +
  answer marker as a reply — within the webhook request, exactly once, with the sweep
  as the failure net; keyboard-class behavior is byte-identical to 57-04.
