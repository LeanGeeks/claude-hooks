# Task 56 — An escalated copy of an async question is indistinguishable from a misroute

**Status:** todo · **Type:** fix · **Created:** 2026-12-06 · **Rev:** 2

Executed as rows 57-01/57-02 of the epic
[`57_ack_destroys_notification_body/`](./57_ack_destroys_notification_body/) — bundled
with task 57 because both edit the same relay render paths and must land together (57's
ordering note). Start with the epic's [state.md](./57_ack_destroys_notification_body/state.md);
this file remains as the problem record and the wording source for the banner.

Found from live use in hyppie-flow. Q-663 (`docs/questions/for-designer.md`, routed
`@ux`) escalated on schedule, and the operator read the copy in his own chat as a
routing bug — nothing in the message says it is an escalation.

## Evidence (2026-12-06, relay on h02)

| Row | id | chat | created_at | state |
|---|---|---|---|---|
| parent | 10086 | 368002897 (natasha) | 2026-12-05T09:33:20Z | open |
| child | 10168 | 108296207 (anton) | 2026-12-06T09:33:35Z | open |

`[questions] escalate_after = "24h"` in hyppie-flow's `roles.toml`; the child is the
reaper's duplicate, 24 h after the parent to the second. Routing itself was correct
(`**Routed to:** @ux`, no client-side fallback, so no ⚠️ note).

## Problem

Two gaps, both in the escalated copy of an `ask`:

1. **No banner.** The reaper sends `render_body(payload_for(row), "open")` — the
   parent's body byte for byte, same keyboard
   (`relay_server/reaper.py:1180`, send at `:1243`). The copy keeps the original
   `for: UX/UI designer` line and reads exactly like a question misrouted to the
   operator. Task 23-02 specified it that way ("a duplicate of the row's rendered
   body", `tasks/23_async_questions/23-02-relay-nudge-escalation.md` §3), so this is
   a spec gap, not an implementation slip — but the blocking AskUserQuestion path
   already solved it: its escalation copies carry a banner and are re-titled to the
   default role ("this copy really is addressed to the operator",
   `tasks/15_human_roles/15-05-escalation_opus.md` §2).
2. **Wrong provenance when the copy is answered.** A tap or reply on the child is
   recorded against the parent with `via: "button"` / `"reply"` — a medium marker,
   not a copy marker (`app.py` `_apply_text_answer` ~:2871, `_handle_callback_query`
   ~:3003, feed shape `_format_answer_rows` ~:1357). The listener then writes
   `**Answer:** @ux …` from the index entry's role
   (`questions_listen_lib.py:1689`), so an operator decision is recorded as the
   designer's. The blocking path appends ` (answered by Operator)` for exactly this
   (15-05 §3, brd §5.6); the async path has nothing.

## Fix

Both halves are relay-side; the provenance half also touches the listener. One
redeploy covers both.

### 1. Banner on the escalated copy (relay)

Prepend one line to the child's body in `_escalation_pass`, above the copied text —
not inside `render_body`, which nudges and edits also use.

- The relay must not learn what a role is (23-02 invariant 4), so the banner is
  generic; the original `for:` line already names the role. Duration comes from the
  stored payload's `escalate_after_sec`, humanized (`24h`, never `86400`) as 15-05
  required. Proposed wording, open to the operator:

  > ⏳ No answer in 24h — this is an escalated copy. The original is still live in
  > its own chat; the first answer wins, and you can decide instead.

- Alternative, rejected for now: a client-supplied banner string at send time
  (could name the role, 15-05 style) — new API field, stored in the payload, for
  wording the `for:` line already carries.
- Re-titling the copy to the default role (15-05 does) is **deliberately not**
  done: the body is client-rendered HTML, opaque to the relay; the banner makes it
  unnecessary.

### 2. Provenance of an answer given on the copy (relay + listener)

- Relay: in the two parent-attribution branches, mark the recorded answer — e.g.
  `escalated: true` in the dict passed to `_record_answer` — and pass it through
  `_format_answer_rows` into the feed event. An old relay simply omits the field.
- Listener: when the event carries it, suffix the provenance the way 15-05 does —
  `**Answer:** @ux (answered by Operator), …` — keeping both facts (who it was
  asked of, who decided). Not a plain `@operator`: the entry's `Routed to:` line
  and the answer line should stay consistent with each other.

## Not changed

- Same-chat escalation stays suppressed (51-02; 47 §3 records the operator's
  "fine as is" for the residual case).
- The child inherits no ladder of its own (`nudge_schedule_override` is NULL on the
  inserted row); whether it reminds at all follows the escalation chat's own nudge
  config. Left as is.
- `cancel_escalated_children` edits the losing copy in place; the banner stays on a
  cancelled copy. Cosmetic, left as is.

## Deployment

Relay: redeploy `relay-server-relay-1` on h02 (procedure of 55-06). Listener/MCP:
`./install.sh --yes` + session restart, effective with any relay (the field is
absent against an old relay and both behaviours degrade to today's).

## Tests

- Reaper: the child's sent text starts with the banner; the parent's body and any
  nudge edit do not contain it; duration renders humanized; a retried child send
  (tg_msg_id 0 path) carries it too.
- Webhook: a button tap and a text reply on a child record the answer on the parent
  with the escalation marker in `answer_json` and in the feed event; answers on the
  parent itself do not get it.
- Listener: a marked event writes `@ux (answered by <default role title>)`; an
  unmarked event writes today's `@ux`; the finalize text in the chat is unchanged.

## Done when

- An escalated copy is self-describing: the operator can tell a copy from a
  misroute without opening the queue file.
- An answer given on a copy is recorded in the queue as an operator decision, with
  the intended role still visible.
- Everything else is byte-identical for messages that never escalate.
