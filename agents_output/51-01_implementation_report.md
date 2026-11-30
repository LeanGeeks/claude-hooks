# Implementation Report - 51-01 Relay answer sequence and `after_seq` feed

## Summary

Schema v6 adds `messages.answer_seq`, allocated only by the `messages_answer_seq_alloc` trigger (no Python call site assigns it), with the partial unique index, the feed index and an O(n) temp-table backfill in `(answered_at, id)` order. `GET /v1/answers` takes optional `after_seq` (wins over `after`; same predicate on fast path and parked re-fetch), every row carries `answer_seq`; `AnswerResponse` gains optional `answered_at`/`answer_seq`; `RelayClient.get_answers(after, wait, after_seq=None)` sends `after_seq` only when not None.

## Files Created

- relay-server/tests/test_answer_seq.py — 17 tests: incident, both-before-one-poll, group flip, escalated copy, no-`after_seq` unchanged, per-id endpoint, v5->v6 migration + backfill order, fresh==migrated schema, 10k backfill speed, EXPLAIN QUERY PLAN, unique index/stability, client param shape.

## Files Modified

- relay-server/relay_server/db.py — SCHEMA_VERSION 6; column, indexes, trigger in fresh DDL (column last, so fresh == migrated); `MIGRATIONS[6]`.
- relay-server/relay_server/app.py — `after_seq` query/feed branch, `answer_seq` in feed SELECT and rows, `_terminal_response` fills `answered_at`/`answer_seq` (+ `_iso_or_none`). Writers (`_record_answer`, group flip) untouched.
- relay-server/relay_server/models.py — `AnswerResponse.answered_at`, `.answer_seq` (optional; dropped by `exclude_none` unless answered).
- relay-server/relay_server/client.py — `get_answers(after_seq=None)`, docstring rewritten (no longer says to page by advancing `after`).
- relay-server/tests/test_schema.py, test_answer_feed.py, test_relay_nudge_escalation.py — schema-version asserts 5 -> 6 only (existing ordering test untouched).

## Verification

- Compile/import: PASS (`python3 -m py_compile relay_server/*.py`; suite imports everything).
- Relay suite: 362 passed, 0 failed (`cd relay-server && ./.venv/bin/python -m pytest tests -q`; baseline 345 + 17 new).
- Hooks suite (client.py touched): `python3 tests/run_all_tests.py` -> Ran 3100 tests, OK (skipped=2), exit 0 (matches baseline).
- New tests vs pre-change code (HEAD copy of relay_server run against the new test file): 14 failed, 3 passed. Failures: the incident, both-before-poll, `after_seq` wins, group flip, escalated copy, no-`after_seq` (no `answer_seq` key), per-id endpoint, v5->v6 migration (version stays 5 / no column), schema identity, 10k backfill, both EXPLAIN tests, unique/stability (no column), client `after_seq` (param not sent). Pass on old code by nature: cancelled response has neither field, client default params, `after_seq` long-poll wake (old code ignores the param and still returns the row).
- EXPLAIN QUERY PLAN (in tests):
  - `SELECT COALESCE(MAX(answer_seq),0)+1 FROM messages WHERE answer_seq IS NOT NULL` -> `SEARCH messages USING COVERING INDEX messages_answer_seq_unique (answer_seq>?)` (partial index used, no scan).
  - Seq feed query -> `SEARCH messages USING INDEX messages_answer_feed_seq (telegram_chat_id=? AND installation_id=? AND answer_seq>?)`.
- Backfill of 10,000 answered rows runs inside the 5 s bound (asserted in test).

## Decisions

- Backfill `UPDATE` runs before the trigger is created in the migration, so it cannot re-fire it.
- Test v5 DB is built by dropping the v6 objects from a fresh DB (`DROP COLUMN`), not hand-written DDL; the v3 helper exists but is too old to give a faithful v5.
- `after_seq` feed query orders by `answer_seq` and uses `messages_answer_feed_seq`; `answer_seq` is added to the SELECT of the legacy query too (rows always carry it, P0-2).
- Pre-existing tests that asserted version 5 were bumped to 6 (required by the version change).
- Not deployed (51-08).

## Blockers

None.

## Questions for User

None.
