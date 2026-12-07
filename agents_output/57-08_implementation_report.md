# Implementation Report - 57-08 Relay: terminal feedback for the force-reply arm

## Summary

An answered no-buttons question (sent under Telegram's force_reply prompt) now gets its
terminal feedback as a **confirmation reply** — the same 57-03 compose, sent under the
original message via the `send_reply` entry point — instead of the `editMessageText`
Telegram refuses for this class. The sent reply's telegram id is recorded in
`payload_json["confirmed_reply_msg_id"]` before `render_dirty` is cleared, and both the
eager path and the reaper's cleanup sweep go through one shared, id-guarded helper, so no
path can double-send. Keyboard-class behavior is untouched (all 57-04 tests pass as they
stand); relay suite 492 → 498.

## Files Created / Files Modified

- `relay-server/relay_server/render.py` — added `is_force_reply_row(row)`: pure payload
  predicate mirroring the send-time markup decision exactly (no `keyboard` +
  `reply_required` + `kind != "notification"` = the force_reply prompt; there is no
  `force_reply` payload key). Knowable from the row before any Telegram call.
- `relay-server/relay_server/reaper.py` — added the 57-08 shared section:
  `CONFIRMED_REPLY_KEY`, `confirmed_reply_msg_id(row)`, and
  `send_answered_confirmation(conn, backend, *, row, text, message_id)` — guard on the
  recorded id → `send_reply` (quoting the original) → record the id best-effort; returns
  `"already" | "sent" | "failed"`. Lives in reaper because `app.py` already imports this
  module and the reverse import would be a cycle. `_cleanup_sweep`'s `render_dirty` half
  gained one branch: answered + force-reply class → the shared guarded send; every other
  row keeps the existing edit path byte-identically (`if/elif` on `body.strip()`); the
  clear-regardless and `delete_nudge` tail unchanged.
- `relay-server/relay_server/app.py` — `_eager_terminal_edit` gained the force-reply arm:
  class check after the empty-body guard, before any Telegram call; force-reply rows skip
  the doomed edit entirely and ship the compose through `send_answered_confirmation`, with
  the existing flag-clear (and its failure containment) shared by both arms; the edit arm
  is unchanged code, re-indented into the `else`. Docstrings updated, including the budget
  note; `_record_answer`'s history comment now states invariant 3's letter as "one
  `editMessageText` **or** one confirmation send". Imports: `is_force_reply_row`,
  `send_answered_confirmation`. The cancel path's force_reply comment/handling and the
  grouped (D8) flow are untouched.
- `relay-server/tests/test_eager_terminal_edit.py` — section 8 (six tests) plus
  `RejectedFirstReplyBackend`, `_replies_for`, `_plain_reply_fr`; module docstring extended.
  The ten 57-04 tests are untouched and green.
- `relay-server/tests/test_reaper.py` — reworked
  `test_record_answer_hole_plain_text_reply_is_swept` →
  `test_record_answer_hole_plain_text_reply_is_confirmed`: it pinned the exact doomed
  behavior 57-08 removes (eager edit attempted-and-refused, flag left, sweep retries the
  edit), so it now pins the replacement (one confirmation reply, no edit, id recorded,
  flag cleared in-request, sweep only takes the nudge). The sibling keyboard-class hole
  test (`..._button_tap_is_swept`) is untouched and green.

## Verification

- Compile/import: PASS — `py_compile` on all five touched files plus
  `import relay_server.app, relay_server.reaper, relay_server.render` with the three new
  public names; all files AST-parse.
- Relay tests: baseline 492 → **498 passed** after
  (`cd relay-server && ./.venv/bin/python -m pytest tests -q`; +6 new, 1 reworked in
  place). No pre-existing failures; no deploy performed.

## Decisions

- **Ordering — accept-then-record.** After Telegram accepts the send,
  `payload_json["confirmed_reply_msg_id"]` is written in its own UPDATE **before** the
  caller clears `render_dirty` (the flag clear stays the caller's existing statement).
  The alternative — id and flag in the same post-send UPDATE — leaves the named window
  open: a failure of that one UPDATE erases both the id and the clear, and the next tick
  unconditionally re-sends a duplicate confirmation. With the id persisted first, the only
  reachable partial state is "id recorded, flag set", and every tick — eager and sweep
  alike — treats it as settled: clears the flag, sends nothing (pinned by
  `test_confirmation_recorded_with_flag_set_sends_nothing`). Residual hole, documented in
  `send_answered_confirmation`'s docstring: process death between the send's accept and
  the id's UPDATE (one statement wide) can still double-send once — the same at-least-once
  window every other send in the relay carries (the cancel path's `_reply_final_text`
  records nothing at all). A pre-send claim was rejected because it trades that duplicate
  for a permanent silence when the claim lands and the send never fires — the very defect
  this task repairs. Recording is best-effort: if the id's UPDATE fails after a landed
  send, the caller still clears the flag (no re-tick will happen for a terminal row, so
  no duplicate; only dedup bookkeeping is lost).
- **Helper shape.** One shared `send_answered_confirmation` in reaper.py doing guard →
  send → record; callers compose the text themselves through `render.render_body_row` and
  hand it in, so byte-identical compose is by construction (invariant 1) and each caller
  keeps its own flag rule (eager: clear on `sent`/`already`, leave on `failed`; sweep:
  clear regardless, mirroring its existing no-retry-forever rule for refused edits).
- **Class detection.** `render.is_force_reply_row`: `not payload["keyboard"]` and
  `reply_required` and `kind != "notification"` — the exact conditions under which the
  create path attaches the force_reply markup (`HttpTelegramBackend.send_message`).
  The `reply_required` and `kind` conjuncts keep keyboard-less idle notifications (sent
  without any markup, hence editable) out of the class. The sweep branch additionally
  requires `state == "answered"`, so cancelled/expired rows keep their existing sweep
  handling untouched.

## Blockers

None.

## Questions for User

None. Two notes for the orchestrator: (1) per task scope item 2, the budget letter
("one edit → one edit or one confirmation send") is documented in code
(`_record_answer` history comment, `_eager_terminal_edit` and
`send_answered_confirmation` docstrings) — the state.md Log entry at landing should carry
the same deviation note; (2) backfill of the historical rows (8826, 10124) remains the
orchestrator's deploy-time one-off per Out of scope — the new code keys on
`confirmed_reply_msg_id`, so a hand backfill could simply set that key to the manually
sent id (10124's confirm was telegram msg 11974) and clear `render_dirty`.
