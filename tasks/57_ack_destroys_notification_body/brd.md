# Epic 57 — BRD

Two filed defects, one epic: the chat's terminal renders of async messages destroy or
obscure information, and they are authored by polling clients instead of the relay that
holds the canonical text.

**Problem records** (full evidence and narrative — read for context, not for the fix
spec): [task 56](../56_unmarked_escalation_copy.md) — an escalated copy is
indistinguishable from a misroute, and an answer given on the copy is recorded as the
original role's decision. [task 57](../57_ack_destroys_notification_body.md) — acking or
answering destroys the message body in the chat; the Telegram message is the only record
for ack-notifications.

## Evidence in one paragraph

Relay DB, 2026-12-06 (h02): acked notifications (#10051, #10068) and answered async asks
(Q-668/#10103, #10095, #10176) all render as two-line stubs — `✅ <option>` +
`Q-NNN · ws` — their bodies gone; the blocking path (#9970, #10174) keeps its body
because its router composes from a local copy. Q-677 (hyppie-flow, 2026-12-07) shows the
class is live: answered, body destroyed. Escalated child 10168 is the parent's body byte
for byte — no banner; a tap on it records `via: "button"`, so the queue reads
`**Answer:** @ux` for an operator's decision.

## Requirements

- **D1 — Answering preserves the body.** After a terminal answer, the chat message
  shows the original body, then the answer line. No path overwrites `payload_json`
  text with a stub. (57)
- **D2 — The answer line.** `✅ <label>` for a button answer, `✍️ <text>` for a typed
  one, long answers clipped by the existing length-guard budget; an optional send-time
  `provenance` string (e.g. `Q-677 · hyppie-flow`, opaque to the relay) renders as an
  italic line below. Absent field → no line; `qid=None` acks → marker only. (57)
- **D3 — Relay-side and eager.** The terminal edit fires inside the webhook request
  that records the answer — text and `keyboard=None` in one `editMessageText` — with
  today's ~1 s worst-case latency or better, and no dependency on any client machine
  being awake. The reaper sweep remains the net for a failed edit, not the mechanism. (57)
- **D4 — The escalated copy is self-describing.** The child's sent text starts with a
  generic banner naming it an escalated copy and the elapsed `escalate_after`,
  humanized (`24h`, never `86400`). Proposed wording (operator may adjust before 57-01):
  `⏳ No answer in 24h — this is an escalated copy. The original is still live in its
  own chat; the first answer wins, and you can decide instead.` The parent's body, and
  any nudge, never carries it. (56)
- **D5 — Provenance of a copy-answer.** A tap or typed reply on a child records the
  answer on the parent with an `escalated` marker; the feed carries it; the listener
  renders `**Answer:** @ux (answered by <default role title>), …` so the queue keeps
  both who it was asked of and who decided. Old relays omit the field and everything
  degrades to today. (56)
- **D6 — Clients stop authoring terminal text.** The listener makes no Telegram-visible
  edit at all; the blocking router no longer composes or PATCHes finalize text (the
  webhook owns it); the MCP server populates the `provenance` field at ask/notify send.
  (57)
- **D7 — No schema change, no new hot-path API.** `answer_json` / `payload_json` /
  the feed shape absorb everything; the one new payload field is optional and
  send-time-only. (57)
- **D8 — Everything else is byte-identical** for messages that never escalate and never
  receive a terminal edit: creation, nudges, expiry, cancel, the grouped
  (AskUserQuestion) flow — which is already relay-side and body-preserving — unchanged. (56/57)

## Out of scope (recorded, not solved here)

- A body-preserving **withdraw** render (`questions_ops.withdrawn_text` still replaces;
  P0-7). Follow-up task.
- Retitling the escalated copy to the default role (56 rejected it; the banner suffices).
- The child's own nudge ladder (56 "not changed").
- Restoring already-destroyed rows (Q-668, Q-677, the acked alarms): `payload_json` was
  overwritten; answered *questions* survive in their queue entries, ack-notifications do
  not survive anywhere. Nothing in this epic reconstructs them.

## Done when

- Task 57's "Done when" holds verbatim: acking a live alarm leaves it readable with an
  ack marker; answering shows question and answer together; no path overwrites
  `payload_json` text with a stub.
- Task 56's "Done when" holds verbatim: a copy is self-describing; a copy-answer is
  recorded as an operator decision with the intended role visible; everything else
  byte-identical.
- Both relay and hooks suites are green with the new coverage, and the degradation
  matrix (state.md invariant 4) is demonstrated by test.
