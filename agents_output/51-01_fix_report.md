# 51-01 fix report

## Change
Only `relay-server/tests/test_answer_seq.py`: added `test_v5_backfill_breaks_answered_at_ties_by_id`.
It builds a v5 DB and inserts five answered rows with explicit ids, in the order 30, 50, 10, 40, 20.
Ids 10, 20 and 30 share one `answered_at`; 40 is earlier and 50 later. After v5->v6 migration it
asserts the `answer_seq` order is `(40,1) (10,2) (20,3) (30,4) (50,5)`, i.e. `(answered_at, id)`.

Finding while proving the test bites: insert order and explicit ids alone do NOT kill the
mutation. SQLite scans in rowid order and its sorter is stable on ties, so a missing `, id`
still yields id order. To make the tiebreak load-bearing, `next_nudge_at` is set descending by id.
The planner uses `messages_nudge_due(state, next_nudge_at)` for `state='answered'`, so the tied
rows reach the sorter in descending id order. This is explained in a comment in the test. It
depends on the planner's index choice, so it is somewhat fragile but fails loudly if the choice changes only
by weakening, never falsely failing. (An earlier attempt using `expires_at` did not bite, because the planner picks
`messages_nudge_due`, not `messages_state_expiry`.)

## Mutation
Backed up `relay_server/db.py` to `/tmp/db.py.bak51`, removed `, id` from the backfill `ORDER BY`.
New test FAILED (`At index 1 diff: (30, 2) != (10, 2)`); the other 17 tests in the file passed.
Restored with `cp`; `diff` against the backup is empty and `git status --short -- relay-server/`
is identical to before. No git checkout/restore used.

## Suite
`cd relay-server && ./.venv/bin/python -m pytest tests -q` (foreground): 363 passed (was 362).
