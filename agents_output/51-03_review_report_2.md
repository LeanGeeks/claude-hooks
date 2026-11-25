# 51-03 review, second pass

Verdict: PASS

- The new TestOutcomes tests build a closed entry (outcome=cancelled, closed_at, token_fp=from-the-mcp). They reach `_mark_entry` directly and through `_terminal` (success and failure), `_advance_only` (ack) and `_drop_pending` (retry). All assert outcome, closed_at and token_fp unchanged.
- Mutation 1 (dropped `and entry.outcome is None`): 2 failures (test_every_write_path_leaves_a_recorded_outcome_final, test_mark_entry_never_overwrites_...). The first review's surviving mutation is now killed.
- Mutation 2 (dropped `and entry.token_fp is None`): 4 failures (the 3 new tests and test_a_recorded_token_fp_is_never_overwritten).
- Restored with cp from /tmp/qll_rev2.py; diff identical, `git status --short` identical to before.
- The `_mark_entry` guards are in the 51-03 implementation hunk of the uncommitted diff, so no code changed near it beyond that implementation. The fixer changed tests only.
- Listen module after restore: 132 tests OK.
- Minor nit, not blocking: the first new test has a vestigial `listener`/assertIsNotNone.
