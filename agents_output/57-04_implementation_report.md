# Implementation Report - 57-04 Relay: eager terminal edit at tap time

## Summary

Every webhook path that flips a row to `answered` via `_record_answer` (typed
reply and button tap, direct and parent-attributed) now ships the terminal
render inside the webhook request through a new shared helper
`_eager_terminal_edit`: 57-03's compose (`render_body_row`) with
`keyboard=None`, `render_dirty` cleared only on Telegram accept
(`is_not_modified` counts), any other failure logged and left for the reaper's
sweep — which is unchanged and remains the failure net. The "do not
reintroduce" comment in `_record_answer`'s docstring was rewritten (not
deleted): old reasoning kept, reversal recorded with its rationale and dated
2026-12-07.

## Files Created / Files Modified

- `relay-server/relay_server/app.py` — added `_eager_terminal_edit` (after
  `_record_answer`); wired it into the four flip sites (`_apply_text_answer`
  plain + escalated-parent branches, `_handle_callback_query` plain +
  escalated-parent branches), always before the existing
  `_cancel_escalated_children` call; rewrote the `_record_answer` docstring's
  "fifth terminal path" paragraph and its rejection paragraph into a dated
  history + reversal (P0-3).
- `relay-server/tests/test_eager_terminal_edit.py` (new) — the eight task
  bullets plus two pinning neighbors (typed-reply eager edit; untagged
  keyboard-less row gets no edit).
- `relay-server/tests/test_reaper.py` — the three tests that pinned the
  pre-57-04 world ("the flip reaches Telegram not at all") reworked to the new
  flow: the button-tap hole test now asserts the eager edit + sweep-as-nudge-
  only; the plain-text-reply test now documents the force_reply/uneditable
  class (eager edit refused → flag left → sweep retries and clears); the
  PATCH-after-flip test now runs flip → eager edit → PATCH → tick.
- `relay-server/tests/test_render_answered.py` — the sweep-consumer test
  reworked: the tap's eager edit ships the compose and clears the flag, ticks
  add nothing, and the sweep's byte-identical compose is pinned by forcing the
  row back into its net; module docstring updated.
- `relay-server/relay_server/reaper.py`, `render.py` — untouched (verified by
  empty diff). No new routes, no schema change.

## Verification

- Compile/import: PASS (`py_compile` on all four touched files; `import
  relay_server.app` and the test module import cleanly).
- Relay tests: baseline 482 → **492** after
  (`cd relay-server && ./.venv/bin/python -m pytest tests -q`), no failures,
  no skips beyond the pre-existing environmental set (none in this suite run).

## Decisions

- **Helper shape**: one shared `_eager_terminal_edit(conn, backend,
  message_id)` used by all four flip sites (invariant 1 — byte-identical
  render regardless of path). It takes only the answered row's id and re-reads
  the row itself, which enforces the read-after-write ordering by construction
  (the compose needs the post-flip `answer_json` + `state='answered'`; the
  same ordering the cancel path uses). For the parent-attributed taps the
  callers pass the *parent's* id, so the edit lands on the parent's chat
  message.
- **Where needs-edit lives**: inside the helper, computed from the fresh row —
  `render_dirty` OR a payload keyboard. The fresh row's `render_dirty` is
  exactly the value `_record_answer` just wrote, so the predicate is §3's
  verbatim and self-consistently handles the mixed-version PATCH race (flag
  already cleared + no keyboard → no eager edit → last-write-wins).
- **Flag clear**: only when the pre-edit read had `render_dirty=1` (an
  ack-notification has no flag to clear — avoids a pointless write per ack);
  on `is_not_modified` the code falls through to the same clear; a failed
  clear is logged and left to the sweep (the accepted body is already correct
  and byte-idempotent on re-derivation).
- **Empty-body guard**: `body.strip()` skips the edit (an empty
  `editMessageText` is a guaranteed rejection) — the sweep's own rule, which
  then clears the flag itself; keeps the two paths symmetric.
- **Ordering**: eager edit → `_cancel_escalated_children` (unchanged call
  site) → `answer_callback_query` toast (unchanged, last). The parent's edit
  precedes the child cancellation edits; pinned by index-order assertion.
- **`is_not_editable`** (force_reply questions with no buttons) is treated per
  spec as a plain failure: logged, flag left, sweep retries and clears —
  exactly the pre-57-04 sweep outcome for that class, now demonstrated by the
  reworked plain-text-reply reaper test.

## Blockers

None.

## Questions for User

None.
