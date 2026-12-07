# Fix Report - 57-08

## Fix Applied
`relay-server/relay_server/reaper.py`, in `send_answered_confirmation`: the caller's
snapshot guard remains as the first line (cheap pre-filter, contract unchanged), and a
new authoritative check was inserted immediately before `backend.send_reply` — a
read-only closure `_fresh_id()` that re-selects `payload_json` from the database by
`message_id` and re-runs `confirmed_reply_msg_id()` on it, dispatched through
`run_in_thread` (the module's usual mid-function pattern: plain SELECT closure like
`_fetch_stale`/`_load_open_message_any`, no `with conn:` needed for a read). If the
re-read finds a recorded id, the helper returns `"already"` without sending — so an
eager-path send and a concurrently-fetched sweep tick can no longer both pass their
snapshot guards and both send; whichever path records first makes the latecomer's
re-read see the id. A re-read failure is caught, logged, and the send proceeds
(gating the chat's confirmation on a guard that could not read would trade the
window for silence — and the helper must not raise, per its documented failure
containment). Returns stay `"already" | "sent" | "failed"`; no sequential-path
behavior change (the re-read returns None → proceeds; one extra SELECT per actual
send). The docstring's Idempotence paragraph now describes the two-stage guard
(snapshot pre-filter + pre-send DB re-read) and the closed fetch-staleness window
precisely, adds the re-read-failure containment clause, and keeps the residual
one-statement process-death hole verbatim.

## Test Added
`tests/test_eager_terminal_edit.py` section 8:
`test_stale_snapshot_racing_the_record_sends_nothing` — a two-actor simulation using
the real helper for both sides, with the staleness arising at fetch time exactly as
in production. The row is created via the API (force-reply class) and hand-flipped
to the mid-flight state (mirroring `_record_answer`'s UPDATE: `state='answered'`,
`render_dirty=1`, `answer_json`, `answered_at`, `next_nudge_at=NULL`, no id
recorded). The tick-side snapshot is SELECTed at that instant — *before* the eager
side runs its real guarded send-and-record on a fresh fetch ("sent", id recorded) —
so the latecomer's `row` genuinely predates the record, the same fetch-before-write
interleave as a 30 s sweep tick racing the sub-second eager write. Driving the stale
snapshot through the webhook or `reaper_tick` is impossible (each re-fetches fresh),
so the helper — the seam both production callers funnel into — is invoked directly;
the construction is stated in the test's docstring. Assertions: the stale call
returns `"already"`, `backend.replies` still holds exactly one confirmation (its
compose pinned), the recorded payload id is untouched, `render_dirty` stays 1 (the
helper never clears; callers do), and a following production `reaper_tick` sends
nothing, clears the flag, retires the row with the one confirmation, and makes zero
Telegram calls for this row. Falsification check: with the re-read block excised
(pre-fix helper), the test fails with the stale call returning `"sent"` — the
duplicate send — then the fixed file was restored.

## Verification
- Compile: PASS (`python3 -m py_compile` on both touched files)
- Relay suite: 499 passed (was 498; `test_eager_terminal_edit.py` alone 17 passed),
  0 failures

## Blockers
None.
