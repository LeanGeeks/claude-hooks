# Fix report - 55-01 (three LOW findings)

All changes in relay-server/. Suite: 441 passed (435 before, +6 new test cases).

1. Seq allocation: relay_server/usage.py:172, write_batch now runs `BEGIN IMMEDIATE` as the first statement inside `with conn:`, before the counter SELECT. The write lock is held for read, allocate and write-back, so a second writer cannot read the same counter. Rollback on error is unchanged.
2. after_seq: relay_server/usage.py:224, export_rows clamps `after_seq` to 0.._INT_MAX (2**62). Decision: clamp, not 422, consistent with `limit`, which is also clamped. An out-of-range cursor gives an empty page (200, more=false) instead of a 500.
3. Bool as number: relay_server/usage.py:59-65, a before-validator on five_hour_pct and seven_day_pct rejects bool (422). Counts and resets_at already use StrictInt, which rejects bool; pinned by tests, no code change needed.

New tests (relay-server/tests/test_usage.py, appended):
- test_write_batch_takes_write_lock_before_reading_counter (trace callback: BEGIN IMMEDIATE precedes the counter SELECT)
- test_export_after_seq_out_of_int64_range_is_not_500 (2**63, 2**70, 10**30 give 200 and an empty page)
- test_booleans_rejected_for_numeric_fields x4 (five_hour_pct, seven_day_pct, five_hour_resets_at, bucket messages)

Verified by reverting the three fixes: the lock, after_seq and the two pct bool tests fail (4 failures). The resets_at and count bool tests pass either way, as expected. Fixes restored; full suite 441 passed.
