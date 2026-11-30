# 51-01 review report (second pass)

Verdict: No issues

- New test `test_v5_backfill_breaks_answered_at_ties_by_id` (relay-server/tests/test_answer_seq.py:314-345): explicit ids inserted 30,50,10,40,20; ids 10/20/30 share one answered_at; asserts (id, answer_seq) == (40,1),(10,2),(20,3),(30,4),(50,5), i.e. (answered_at, id) order.
- Insert order differs from id order. Because SQLite's stable sorter would mask a missing tiebreak under rowid scan, the fixer set next_nudge_at descending by id so the messages_nudge_due index feeds tied rows in descending id order. Documented in a comment; planner-dependent but can only weaken, not falsely fail.
- Mutation: removed `, id` from the backfill ORDER BY (db.py:203). New test FAILED, other 17 in file passed. Restored via cp; diff vs /tmp backup empty; git status --short -- relay-server/ unchanged (same 7 M files + untracked test_answer_seq.py).
- Scope: the fix report claims only test_answer_seq.py changed; tracked-file diff stats match the first review's set (app, client, db, models, 3 tests), db.py ORDER BY intact.
- Relay suite (foreground): 363 passed.
