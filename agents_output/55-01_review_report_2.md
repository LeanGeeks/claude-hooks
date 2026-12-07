# Review Report 2 - 55-01 Relay usage store (pass 2, after fixes)

## Verdict: PASS (0 BLOCKER, 0 HIGH, 0 MEDIUM, 1 LOW, informational)

Relay suite: 441 passed (`cd relay-server && ./.venv/bin/python -m pytest tests -q`). Base ba87274, changes are only under relay-server/ (plus untracked task dirs, untouched).

## 1. The three LOW fixes are real and pinned
Mutations (cp backup, mutate, run tests/test_usage.py, restore from backup; md5 of usage.py identical before/after, git status unchanged):
- Remove `BEGIN IMMEDIATE`: test_write_batch_takes_write_lock_before_reading_counter fails.
- Remove the `after_seq` clamp: test_export_after_seq_out_of_int64_range_is_not_500 fails.
- Disable the bool-pct validator: test_booleans_rejected_for_numeric_fields[five_hour_pct_true] fails.
The resets_at and count bool cases are covered by StrictInt (no code change needed, tests pin the behaviour).

## 2. BEGIN IMMEDIATE vs the shared connection
Facts: db.connect uses `sqlite3.connect(..., check_same_thread=False, timeout=30)` with default isolation_level (legacy implicit transactions, no autocommit flag). Python is 3.12 (Dockerfile `python:3.12-slim`; venv 3.12.3). Every DB call goes through run_in_thread, which holds _conn_lock, so there is one thread on the connection at a time (db.py even documents composing BEGIN IMMEDIATE). No other code in relay_server uses BEGIN.

Exit paths of write_batch (`with conn:` wraps the BEGIN):
- Success: the with-block commits, in_transaction False.
- Any exception after BEGIN (IntegrityError, e.g. FK failure verified live; OperationalError; anything): `with conn` rolls back, in_transaction False (verified live for the FK error).
- Validation errors: pydantic validates in the route before write_batch is called, so no BEGIN has happened.
- BEGIN itself failing: the with-block rolls back (nothing leaked).
Residual hazard: if another code path left an implicit transaction open on the shared connection (a write executed without commit/`with conn`), `BEGIN IMMEDIATE` would raise "cannot start a transaction within a transaction" (reproduced by hand on a deliberately dirty connection; it then rolls back and clears the state, so only that one request 500s). To test whether such a path exists, I ran the whole suite with a temporary plugin (in the scratchpad, not in the repo) wrapping db._run_locked to record `conn.in_transaction` on entry and exit of every call that receives the connection: 0 leaks across 441 tests. Callbacks without the connection as an argument are not covered by that check, hence the LOW below.

## 3. Valid inputs
Verified: pct 0, 0.0, 100.0, 41, 100, 41.5 accepted (stored as float); True, -0.1, 100.1 rejected. after_seq 0 is unchanged; a large valid seq is below 2**62 so is not altered; negatives clamp to 0; huge values give an empty 200 page. The suite's export/replay tests all pass.

## Issues
### Issue 1 [LOW, optional]
- File: relay-server/relay_server/usage.py:172
- Problem: BEGIN IMMEDIATE is fragile to an implicit transaction left open by some future route (the failure is a 500 for one request, self-healing because of the rollback). Today no such path exists (see the suite-wide check).
- Fix (optional): guard with `if conn.in_transaction: conn.rollback()`-free alternative is not needed; or accept as is. No action required for this task.

## Questions for User
None.
