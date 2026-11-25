# 51-03 fix report

## Tests added (tests/test_unit_questions_listen.py, class TestOutcomes)
- test_mark_entry_never_overwrites_an_outcome_closed_at_or_token_fp: calls `_mark_entry` directly on a closed entry with a different outcome, closed_at and token_fp; all three stay.
- test_every_write_path_leaves_a_recorded_outcome_final: `_terminal` (success), `_advance_only` (ack) and `_drop_pending` (retry) on a closed entry; outcome, closed_at and token_fp unchanged.
- test_a_failed_terminal_write_does_not_replace_a_recorded_token_fp: failing `_terminal` leaves the recorded token_fp alone.
- Existing test_a_recorded_token_fp_is_never_overwritten already covered token_fp via the full cycle; the new tests pin it at the unit and path level.

## Code changed?
No. `_mark_entry` already guards both (`entry.outcome is None`, `entry.token_fp is None`); the tests pass on current code.

## Mutation result
Backup at /tmp/qll_backup.py, restored with `cp` (diff identical, git status unchanged apart from the pre-existing modified files).
- Outcome overwrite (dropped `and entry.outcome is None`): 2 new tests fail (previously no test failed).
- token_fp overwrite (dropped `and entry.token_fp is None`): 4 tests fail (the 3 new plus the existing one).

## Suites
- Listen module: 132 tests OK.
- Full suite: Ran 3160, OK (skipped=2).
