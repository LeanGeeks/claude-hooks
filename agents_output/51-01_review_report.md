# Review Report - 51-01 Relay answer sequence and `after_seq` feed

## Verdict: PASS

No BLOCKER or HIGH issues. 1 LOW issue (test gap, non-blocking).

## Completeness Check

- Schema v6: column, partial unique index, feed index, trigger and backfill in `MIGRATIONS[6]` match architecture §1 (db.py). The fresh DDL carries the same objects, with the column last so table_info matches a migrated DB. The migration path runs only `MIGRATIONS` (not `SCHEMA_SQL`), so a v5 DB is never hit by an index on a missing column.
- Backfill: temp table keyed by id, `ROW_NUMBER() OVER (ORDER BY answered_at, id)`, one UPDATE, drop. It is O(n) and runs before the trigger exists.
- No Python call site assigns `answer_seq` (grep over relay_server: only SELECT/response use). The two writers (`_record_answer` at app.py:1481 and the group flip at :1851) are untouched. The group flip is a multi-row UPDATE, so the trigger fires per row; the test confirms 3 distinct seqs.
- `GET /v1/answers`: `after_seq` is optional and wins over `after`. The `_fetch_answers` closure is shared by the fast path and the parked re-fetch, so both use the same predicate. Without `after_seq` the query is unchanged apart from the added `answer_seq` column and key (invariant 3).
- `AnswerResponse` has `answered_at` and `answer_seq`. `_terminal_response` fills them only for answered rows. Cancelled/expired rows omit both (route uses exclude_none; tested).
- `RelayClient.get_answers` sends `after_seq` only when not None (`0` is sent). The docstring is rewritten and no longer says to page by `after`.
- Rollout matrix: an old listener against a v6 relay sees only an extra row key. A new listener against an old relay is ignored by the unknown param. No change in either direction.
- No deploy, and no changes outside relay-server/.

## Verification run

- `py_compile relay_server/*.py`: OK.
- Relay suite: 362 passed (before and after mutation testing).
- I did not run the hooks suite. The client.py change is a conditional param plus a docstring, with no reason to doubt it.

### Mutation testing (backups in /tmp/rv51, restored by cp; diff clean, git status identical, suite 362 passed afterwards)

| Mutation | Result |
|---|---|
| seq feed `ORDER BY id` instead of `answer_seq` | caught (both-before-poll, after_seq-wins) |
| backfill `ORDER BY id` instead of `(answered_at, id)` | caught (v5 migration, 10k backfill) |
| trigger allocates `NEW.id` instead of MAX+1 | caught by 6 tests (both-before-poll, escalated copy, schema identity, stability, etc.) |
| `answer_seq > ?` changed to `>=` | caught (incident test, group test) |

The tests verify the spec's requirements and do not just accommodate the implementation. The incident test polls between the newer and the older answer, and also asserts the old id cursor loses the row.

## Issues

1. **LOW** - relay-server/tests/test_answer_seq.py:222-240 (`_build_v5_db`) - The backfill tie-break is untested. Every `answered_at` is distinct (3 hand values; `(i*7919)%100000` in the bulk case), so `(answered_at, id)` with equal timestamps is never exercised. A mutation that drops `id` from the ORDER BY would survive. Fix: add a v5 row set where two answered rows share an `answered_at` (id order differs from insert order if possible) and assert id breaks the tie. Not blocking, because the SQL itself is correct.

## Questions for User

None.
