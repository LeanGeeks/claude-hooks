# 57-03 — Relay: the answered render composes

**Status:** todo · **Depends on:** — · **Touches:** `relay-server/` only

Task 57's render half. **Read first:**

- [brd.md](./brd.md): D1, D2, D7, D8.
- [architecture.md](./architecture.md): §2, §4.
- [`tasks/57_ack_destroys_notification_body.md`](../57_ack_destroys_notification_body.md):
  the "Cause" section and the idempotence trap.
- `relay_server/render.py`: `render_body` (`:115`), `render_body_row` (`:129`),
  `awaits_human`, the length guard (brd §2.6 conventions).
- `relay_server/app.py`: `_record_answer` (`:1493`) — what `answer_json` holds
  (`{option_idx, label, value, via}` or `{text, via}`); the create path's payload
  model (where the optional `provenance` field lands).
- `relay_server/reaper.py`: `_cleanup_sweep` (`:662`) — the render's first consumer
  after this task; `cancel_escalated_children`'s no-`final_text` render — the
  in-repo pattern for derive-don't-persist.

## Scope

1. **The compose** in `render.py`: a terminal `answered` row renders
   `strip_tag(payload["text"])` + blank line + `✅ <label>` (button) or `✍️ <text>`
   (typed) from `answer_json`, clipped by the existing length-guard budget, + optional
   italic `provenance` line from the payload. `qid=None` acks carry a label
   ("Acknowledge") and render marker-only when no provenance exists. The natural seam
   is `render_body_row`; keep `render_body(payload, state)`'s signature working for
   its existing callers (create, sweep-without-answer) — an answered row without
   `answer_json` renders as today (body, untagged).
2. **Idempotence**: the marker/answer/provenance lines are computed at render time
   only; nothing in this task writes `payload["text"]`. Re-rendering is
   byte-identical (P0-2).
3. **Send-time `provenance`**: the message-create model accepts an optional string,
   stored in the payload, opaque. No other payload semantics change.
4. **Tests** (`relay-server/tests/`, e.g. `test_render_answered.py`):
   - button answer, typed answer, ack-notification (label-only), long answer clipped,
     provenance present/absent, `answer_json` absent;
   - byte-idempotence: two renders of the same row are equal; rendering does not
     mutate the row's payload;
   - the sweep renders an answered `render_dirty` row with body + answer line and
     `keyboard=None` (its first live consumer);
   - a cancelled/expired row renders as today (regression).

## Constraints

- `render_body`'s open-state behavior (tag append/strip) is unchanged; non-answer
  consumers (create, nudge, cancel, expiry) see no difference (D8).
- No webhook-edit wiring here — that is 57-04; the sweep is this task's only consumer.
- No schema change (P0-5); relay suite green, counts recorded.
- **No deploy.**

## Done when

- D1/D2 hold at the render-function level, and the sweep — unchanged code, new render —
  turns an answered row into body + answer line instead of body-only.
