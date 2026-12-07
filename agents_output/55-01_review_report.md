# Review Report - 55-01 Relay usage store (schema v7, batch, export)

## Verdict: PASS

No BLOCKER or HIGH issues. Base ba87274, uncommitted tree reviewed against architecture.md §3, §4, §8 and state.md.
Compile of usage.py, app.py, db.py and test_usage.py is clean. Relay suite: 435 passed (baseline 370, +65). The 5000-bucket batch took 0.071 s (limit 2 s). Only relay-server/ is touched (no diff outside it).

## Completeness Check

- Schema v7 (db.py): met. SCHEMA_VERSION=7. The DDL matches §3.1 column for column in SCHEMA_SQL and in MIGRATIONS[7]. Every statement is CREATE ... IF NOT EXISTS or INSERT OR IGNORE, and no existing table is altered. init_schema is a no-op at v7 (it re-runs the IF NOT EXISTS script). Tests: test_v6_migrates_to_v7_with_rows_intact, test_fresh_database_is_v7_and_init_twice_is_noop.
- usage.py models: met. extra="forbid" is set on UsageSample, UsageBucket and UsageBatchRequest. Every §3.2 rule is enforced: schema Literal[1]; the machine regex; the 2000/5000 caps; sample_id 24 hex; observed_at strict Z with a 24 h-ahead check; account and session_key 12 hex or unknown; StrictBool for fresh and changed; pct 0..100 or null; StrictInt resets_at; cc_version regex; bucket_start on the 300 s grid; model, kind, variant, project (no `/`, `\` or NUL, max 128) and entrypoint; non-negative StrictInt counts. Each has a parametrized 422 case in test_usage.py (BAD_BODIES, 40 cases, plus the too-many-samples/buckets tests). The tests also assert that nothing is stored after a 422.
- Write path (write_batch): met. One `with conn:` transaction inside run_in_thread, which is serialised by _conn_lock. The counter is read once, and each new sample or bucket row takes ++seq. Duplicate samples (INSERT OR IGNORE, rowcount 0) get no seq. The bucket upsert has `DO UPDATE ... WHERE <any count> IS NOT excluded.<count>`, so an identical re-post has rowcount 0, no write and no seq. A changed row gets a new seq and updated_at. The counter is written back once at the end, and a failure rolls the whole thing back, counter included. Replay is a no-op. The response keys match §3.2.
- Export (export_rows): met. The scope subquery is `i.id = me.id OR (me.bound_user_id IS NOT NULL AND i.bound_user_id = me.bound_user_id)`, applied in the WHERE of both table queries. Rows of another bound user cannot match. A NULL-bound caller can only match itself, and NULL = NULL is never true. Each table is queried with LIMIT limit+1 and ORDER BY seq, then merged and sorted by seq, with more and next_seq computed as in §3.3. limit is clamped to 1..20000 and the default is 5000. Rows carry installation_id and installation_label. Seqs are globally unique across the two tables, so the merge is correct.
- Routes (app.py): met. Both routes use Depends(require_installation) and run_in_thread. app.py stays thin. The 401 test covers no token and a revoked token on both routes.
- README: met. Endpoints and the scope rule are documented.
- Existing tests: the only changes are the schema-version asserts 6 to 7 in test_answer_feed.py, test_answer_seq.py, test_relay_nudge_escalation.py and test_schema.py (plus a comment line in test_schema.py). Nothing else changed. Confirmed in git diff.

## Mutation tests (backup via cp, restored via cp, md5 of usage.py and test_usage.py identical afterwards, git status and git diff hash identical)

- extra="forbid" on UsageBucket changed to ignore: test_validation...[unknown_bucket_field] fails. Caught.
- Export scope widened to all installations (user-match condition replaced by 1=1): test_export_scope_by_bound_user fails. Caught.
- Removed the change-detection WHERE from the upsert: test_bucket_insert_unchanged_changed fails. Caught.
- Grid check `% 300` changed to `% 1`: bucket_start_off_grid fails. Caught.
- project check reduced to NUL only: project_slash fails. Caught.
- Replacing only `me.bound_user_id IS NOT NULL` with 1=1 survives, but that is an equivalent mutant, because `i.bound_user_id = NULL` is never true. It is not a test gap.

## Issues Found

### Issue 1: [severity: LOW]
- **File:** relay-server/relay_server/usage.py:~190 (write_batch)
- **Problem:** The counter is read with a plain SELECT before the implicit write transaction begins (Python's default isolation does not BEGIN on SELECT). Within one process this is safe because _conn_lock serialises access. With a second relay process or worker on the same DB file, two writers could read the same counter and both allocate the same seq. The relay is deployed single-process today, so this is latent.
- **Fix:** Run `conn.execute("BEGIN IMMEDIATE")` before reading the counter, or fold the read into the first write. Optional.

### Issue 2: [severity: LOW]
- **File:** relay-server/relay_server/usage.py (export_rows) and app.py get_usage_export
- **Problem:** `after_seq` is an unbounded Python int. A value of 2**63 or more reaches sqlite and raises OverflowError, which gives a 500 instead of a 422. The client never sends such a value.
- **Fix:** Declare `after_seq: int = Query(0, ge=0, le=2**62)`. Optional.

### Issue 3: [severity: LOW]
- **File:** relay-server/relay_server/usage.py:UsageSample.five_hour_pct and seven_day_pct (Pct)
- **Problem:** pydantic's lax float accepts a boolean, so `true` is stored as 1.0 (verified). fresh, changed and the counts use Strict types, so this one is inconsistent. It is harmless for the privacy allowlist.
- **Fix:** Optional: use StrictFloat or StrictInt|StrictFloat for the pct fields.

## Decision on empty strings (model, project, entrypoint)

Accept the empty string; do not require min_length=1.
- §3.2 specifies only maxima and character classes, and the implementer followed it literally. Adding a minimum would be an unrequested rule.
- The client always sends "unknown" when a value is absent, so an empty value never occurs in normal operation. The primary key still keeps an empty string distinct from "unknown", which is harmless.
- Empty strings carry no content, no path and no token, so the §8 privacy allowlist is not weakened.
- If a stricter rule is wanted, make it a spec change in architecture.md and apply it to the client in 55-03 as well. Note that this would turn a client bug into a dropped batch.

## Code Quality Notes

- MIGRATIONS[7] is a set of single-quoted strings with embedded \n, which is hard to read but equivalent to the DDL.
- Tests exercise the real app through the conftest client. No network, and FakeTelegramBackend is used via conftest. The assertions are on concrete values.
- The seq-sharing, exact-limit boundary and limit-cap (20000) tests are good extras.
- A rejected batch is proven to store nothing. Within-batch duplicate keys work (the second is treated as a duplicate or an update).

## Questions for User

None.
