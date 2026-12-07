# Task 57 — Acking (answering) an async message destroys its body

**Status:** todo · **Type:** fix · **Created:** 2026-12-06 · **Rev:** 4

This is an epic folder: [`57_ack_destroys_notification_body/`](./57_ack_destroys_notification_body/).
Start with its [state.md](./57_ack_destroys_notification_body/state.md). The epic also
discharges task 56 (rows 57-01/57-02); this file and
[`56_unmarked_escalation_copy.md`](./56_unmarked_escalation_copy.md) remain as the
problem records. Where the epic's brd.md differs from the Fix section below, the brd
wins (it records two rev-4 decisions: the router finalize retirement is in-epic, not a
follow-up; the late-answer note is dropped from the chat and kept in the queue only).

Reported by the operator: an epic-driver alarm notification (`notify(ack=True)`,
acdn-workspace) is acked in Telegram and the message that carried the alarm is
edited down to a two-line stub — the alarm text is gone. The same happens to
answered async questions; only ack-notifications lose the information entirely.

## Evidence (relay DB, 2026-12-06)

| Row | What | Current canonical text after the tap |
|---|---|---|
| #10051, #10068 | ack-notifications, acked | `✅ Acknowledge` + `<i>acdn-workspace</i>` — body destroyed |
| #10103 (Q-668), #10095, #10176 | async asks, answered | `✅ <option>` + `<i>Q-NNN · ws</i>` — question body destroyed in the chat |
| #9970 (AskUserQuestion push), #10173/#10174 (permission requests) | blocking path, answered | **original body preserved**, tag dropped |

The alarm the operator pasted (#10092, `[epic-driver 037] ALARM step_timeout
h01-export-go`) is still open with its text; acking it today destroys it the same
way.

## Cause

1. The listener's finalize builds **only** `✅ <answer>` plus a provenance line
   (`questions_listen_lib.py:1728-1755` `_finalize_text`) and PATCHes it as the
   message text (`_finalize`, `:1718-1720`). The answer feed row carries no body,
   so the listener *cannot* preserve what it never had.
2. The relay's PATCH makes the client's text the new canonical body — "stored
   untagged, displayed through the one renderer" (`app.py:873-879`) — and clears
   `render_dirty` (`:907-913`). That flag was set by the webhook's
   `_record_answer` and would have driven a body-preserving re-render through the
   reaper's cleanup sweep; the listener's PATCH lands first and forecloses it.
3. Contrast, twice over: the blocking router composes `body_text + "\n\n" + ✅
   <answer>` from its own copy of the body (`telegram_permission_router.py:1147`
   `finalize_message`) — that is what preserved the #9970/#10174 rows — and every
   relay-side render is body-preserving by construction: `render_body` only
   strips the tag, and the losing escalated copy is cancelled through
   `cancel_escalated_children` with `final_text=None`
   (`reaper.py:363-394`), which renders the original text minus the tag. The
   async listener's `_finalize` is the **only** body-destroying path in the
   system.

## Why the ack case is the worst case

An ack carries no information ("Acknowledge" is a constant), and an
ack-notification writes no queue entry anywhere — brd D7: "an entry with a `qid`
writes to a file; one without only finalizes" (`tasks/23_async_questions/brd.md`
D7; the `notify` docstring in `questions_mcp_lib.py` says the same). The Telegram
message **is** the record. Alarms are exactly the messages an operator revisits ("what was that
about?"); after the ack there is nothing to revisit, and the overwrite of
`payload_json` means the relay cannot restore it either. (The sending side — the
epic driver's state — keeps its own copy, but nothing links back to it.)

For answered questions the loss is softer — the queue entry keeps question and
answer — but the chat still cannot show what was asked, which the blocking path
demonstrates is not a deliberate chat-cleanliness policy.

## Operator impact (reported with the filing, 2026-12-06)

The operator's stated reason for leaving alarms un-acked: "I didn't want to lose
the content." A destructive ack trains the human not to use it, and an un-acked
ack-notification then:

- keeps its own nudge ladder (`1d,3d,7d*`) — the received alarm re-pings the
  operator forever (#10092's next rung: 2026-12-07T09:00Z, then every 7 active
  days);
- keeps the `#unanswered` tag, so received alarms masquerade as pending work in
  the hashtag index the operator uses to find what is left;
- has no non-destructive exit: `withdraw` replaces the text too
  (`questions_ops.withdrawn_text` keeps at most a clipped title; a `qid=None`
  entry has no title to keep, so an ack-notification withdraw leaves only
  `🚫 Withdrawn` + reason). Ack loses everything, withdraw loses nearly
  everything — the operator's rational move today is exactly what was observed:
  do nothing, and absorb the nudges.

## Fix

Decide where the body comes from, then make every finalize compose
`original body + "✅ <answer>"` instead of replacing:

- **(a) Server-side render, at tap time (recommended; rev 4).** The answered-state
  render appends the answer line to the payload text (answer is already in
  `answer_json`; the relay learns nothing about roles). The **webhook performs
  the edit in the same request as the answer flip** — `_record_answer` (or its
  caller in `_handle_callback_query`) renders body + `✅` line and issues one
  `editMessageText` with `keyboard=None`, clearing `render_dirty` only once
  Telegram accepts. The listener stops PATCHing text for terminal states and
  makes no Telegram-visible edit at all. The `render_dirty` sweep is demoted
  back to what it was designed as — the net for an edit that failed or never
  ran (`reaper.py:676-679`), not the mechanism.
  **Latency is why the render is eager, not sweep-ridden (operator, rev 4):**
  the sweep ticks every 30 s (`reaper_loop`, `reaper.py:1330`), so sweep-driven
  finalize would put the ✅ and the button removal up to 30 s after the tap —
  a regression against today's ~1 s (the webhook wakes the answer long-poll in
  milliseconds, `app.py:1551`, and the listener PATCH lands within a second).
  This reverses the "do not reintroduce" note at `app.py:1521-1524`: its
  rationale ("buys nothing the sweep does not") assumed the client PATCH
  arrives within a second of the flip; once the listener stops PATCHing, the
  eager render *is* the mechanism. The edit count is unchanged — one
  `editMessageText` per answered message, exactly what the listener's PATCH
  path performs today; no new rate-limit surface (brd §2.7 budget untouched).
  With this, every Telegram edit in the system is relay-originated: send,
  nudge, expiry, cancel, escalation, and now answer-finalize. The blocking
  router's finalize compose+PATCH (`telegram_permission_router.py:1147`) is
  **retired in the same epic, not a follow-up**: once the webhook renders
  eagerly, a second client-authored edit is at best a conflicting author and
  at worst (via PATCH-of-record) persists the marker into `payload_json`,
  which the next render would append again — a double `✅`.
- **(b) Feed carries the body.** The answer row (or a `GET /v1/messages/{id}`)
  exposes the current body; the listener composes and PATCHes as the router does.
  More API surface, same result, still client-raced.
- **(c) Stopgap for acks only.** For `qid=None` entries send no text PATCH at all:
  the ack is already durable in the relay row, and the sweep drops the tag. The
  message keeps its text but shows no "acked" marker — acceptable only until (a)
  or (b) lands.

Whichever is chosen, the provenance line (`Q-NNN · workspace`) moves below the
preserved body. The `late` note does not survive the server-side decision
(rev 4): lateness is queue-side state the relay cannot know, and a chat note
would need the body-carrying API of option (b) on a cold path — the late
answer stays recorded in the queue entry, and the chat shows the ordinary
answered render.

**Idempotence (the one trap).** Under (a) the appended `✅` line must be derived
fresh from `payload["text"]` + `answer_json` on every render and never written
back into `payload["text"]` — otherwise the sweep's next render appends it again.
`cancel_escalated_children`'s no-`final_text` path is the in-repo pattern to
follow.

## Deployment and ordering

- Relay half (a): redeploy `relay-server-relay-1` on h02, the 55-06 procedure.
- Listener half: `./install.sh --yes` + `questions-listen` restart, on each
  machine that runs the listener.
- Mixed versions, both directions: an **old listener against the new relay**
  keeps stubbing until it is updated (no regression, fix incomplete); a **new
  listener against an old relay** stops PATCHing but no `✅` line is appended —
  body preserved, tag dropped by the old sweep, no ack marker. Acceptable
  degradation; note it in the release notes.
- Coordinates with task 56 (both edit reaper/app render paths): 56's banner is
  prepended at the escalation *send*, 57's answer line at the answered *render*;
  neither may strip the other. Land 56 first or together, not interleaved
  half-applied.

## Tests

- Listener/sweep: an acked notification keeps its body, gains an ack marker, loses
  the tag and the keyboard; an answered question keeps body + answer line; a late
  answer appends its note.
- Relay: PATCH-of-record still works for callers that own their body (router);
  the answered render never invents text the chat did not show.
- Regression: expiry and cancel edits remain body-preserving as today.

## Done when

- Acking a live alarm notification (the #10092 class, if it is still open when
  this lands) leaves the alarm readable in the chat with an ack marker.
- Answering a question leaves the question text and the answer visible together,
  as the blocking path already does.
- No path overwrites `payload_json` text with a stub.
