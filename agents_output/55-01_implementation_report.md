# Implementation Report - 55-01 Relay usage store (schema v7, batch, export)

## Summary

Added schema v7 (`usage_counter`, `usage_samples`, `usage_buckets`) as both fresh DDL and `MIGRATIONS[7]`, a new
`relay_server/usage.py` (pydantic models with `extra="forbid"`, batch write, scoped export), and the routes
`POST /v1/usage/batch` and `GET /v1/usage/export` behind `require_installation`. Bucket upsert is a single
`INSERT ... ON CONFLICT DO UPDATE ... WHERE <any count differs>`, so unchanged rows do no write and take no seq.

## Files Created

- relay-server/relay_server/usage.py: models, validation, `write_batch`, `export_rows`
- relay-server/tests/test_usage.py: 65 tests

## Files Modified

- relay-server/relay_server/db.py: `SCHEMA_VERSION = 7`, v7 DDL in `SCHEMA_SQL`, `MIGRATIONS[7]`
- relay-server/relay_server/app.py: import of usage helpers; two thin routes (placed before the answer feed)
- relay-server/README.md: "Usage store" section (endpoints, scope rule)
- relay-server/tests/test_schema.py, test_answer_feed.py, test_answer_seq.py, test_relay_nudge_escalation.py:
  hardcoded `== 6` schema-version asserts changed to 7 (unavoidable consequence of the bump; no other edits)

## Verification

- Compile/import: PASS (py_compile of usage.py, app.py, db.py, tests/test_usage.py; the suite imports them)
- Tests: 435 passed, 0 failed (`cd relay-server && ./.venv/bin/python -m pytest tests -q`). Baseline 370, so +65.
- 5000-bucket batch (HTTP POST through ASGI, one transaction): 0.07 to 0.10 s measured over several runs (limit 2 s).
- Installed (install.sh --yes re-run): not applicable. No docker, no deploy, no network.

## Section 3.2 rule to test map (all in tests/test_usage.py)

| Rule | Test (parametrize id) |
|---|---|
| Unknown top-level field | test_validation_rejects_with_422_and_stores_nothing[unknown_top_level_field] |
| Unknown sample field | ...[unknown_sample_field] |
| Unknown bucket field (`content`) | ...[unknown_bucket_field] |
| `schema` must be 1 | ...[schema_2], [schema_missing] |
| `machine` `[A-Za-z0-9._-]{1,64}` | ...[machine_bad_char], [machine_slash], [machine_empty], [machine_too_long] |
| samples <= 2000 | test_too_many_samples_422 (2000 ok, 2001 is 422) |
| buckets <= 5000 | test_too_many_buckets_422 (5001); test_5000_bucket_batch_under_2s (5000 ok) |
| sample_id 24 hex | ...[sample_id_short], [sample_id_not_hex] |
| observed_at RFC 3339 `Z` | ...[observed_at_not_z], [observed_at_garbage] |
| observed_at <= 24 h ahead | ...[observed_at_future_24h]; test_observed_at_within_24h_ahead_accepted |
| account / session_key 12 hex or `unknown` | ...[account_bad], [session_key_bad]; `unknown` accepted in test_sample_nullable_fields_stored |
| fresh / changed are bool | ...[fresh_not_bool], [changed_int] |
| pct null or 0..100 | ...[pct_over_100], [pct_negative]; null accepted in test_sample_accepted_and_replay_is_duplicate |
| resets_at null or int | ...[resets_at_float], [resets_at_str] |
| cc_version <= 32 `[0-9A-Za-z.+-]` or null | ...[cc_version_bad_char], [cc_version_too_long]; null in test_sample_nullable_fields_stored |
| bucket_start RFC 3339 `Z` | ...[bucket_start_not_z] |
| bucket_start on 300 s grid | ...[bucket_start_off_grid], [bucket_start_seconds_off_grid] |
| model <= 64 `[A-Za-z0-9._:\-\[\]]` | ...[model_bad_char], [model_too_long] |
| kind in main/subagent | ...[kind_bad] |
| variant `(standard\|fast\|long)(-us)?` | ...[variant_bad], [variant_bad_suffix] |
| project <= 128, no `/`, `\`, NUL | ...[project_slash], [project_backslash], [project_nul], [project_too_long] |
| entrypoint <= 32 `[a-z0-9_-]` | ...[entrypoint_upper], [entrypoint_too_long] |
| counts non-negative ints | ...[count_negative], [count_float], [count_missing], [count_overflow] |
| Write: sample duplicate counted, no seq | test_sample_accepted_and_replay_is_duplicate |
| Write: bucket insert / unchanged / changed | test_bucket_insert_unchanged_changed |
| Bucket PK: one differing key column is a separate row | test_bucket_differing_in_one_key_column_is_separate_row (7 columns), test_bucket_machine_is_part_of_key |
| Auth: 401 missing, revoked, bad token | test_auth_required_on_both_routes |
| Export order, paging, more, next_seq | test_export_ordered_by_seq_across_tables_and_paging, test_export_exact_limit_boundary_has_no_more |
| Export limit cap 20000 | test_export_limit_capped_at_20000 |
| Export scope (same user / other user / unbound) | test_export_scope_by_bound_user |
| Migration v6 to v7, fresh v7, init twice | test_v6_migrates_to_v7_with_rows_intact, test_fresh_database_is_v7_and_init_twice_is_noop |

All 422 cases also assert nothing was stored.

## Decisions

- Request field is `schema` on the wire; the model attribute is `schema_version` with `alias="schema"` to avoid shadowing pydantic's `schema`.
- Timestamps accept whole seconds only (`YYYY-MM-DDTHH:MM:SSZ`); no fractional seconds, no offsets.
- `fresh`/`changed` use StrictBool, counts/resets_at use StrictInt with an upper bound of 2**62, so overflow is a 422 not a 500. Pct is plain float with 0..100 (NaN fails the bound).
- Lenient where §3.2 gives only a maximum: `model`, `project`, `entrypoint` may be empty (a poison batch the client cannot fix would be worse than an empty string). `machine`, `sample_id`, `account`, `session_key` are strictly non-empty per their patterns. `cc_version`, when present, must be 1 to 32 chars.
- `limit` and `after_seq` are clamped (limit to 1..20000, after_seq to >= 0) rather than rejected.
- Export scope includes revoked installations bound to the same user (their rows are still that user's data). Merge: each table is read with `limit+1`, merged by seq, truncated to `limit`; `more` is true if more than `limit` rows existed.
- Seq is allocated in Python inside the transaction and the counter is written once at the end; the shared connection lock in `run_in_thread` serialises writers.
- `last_seen_at` is touched by the existing auth dependency, as for every route.

## Blockers

None

## Questions for User

None
