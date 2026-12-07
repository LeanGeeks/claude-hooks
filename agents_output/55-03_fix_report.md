# Fix report - 55-03 (4 LOW review issues)

Files: .claude/hooks/limits_lib.py, tests/test_unit_limits_lib.py, tasks/55_limits_tracking/architecture.md. `.claude/bin/claude-limits` needed no change (it goes through status()/format_status()).

## Issue 1 - usage drift detection (first-wins kept)
- limits_lib.py:447 `seen` gains `sig TEXT` (signature `input,output,cache_read,cw5m,cw1h,cw_other,web_searches`); :482-485 guarded `ALTER TABLE` for an older local.sqlite; :612-646 `_scan_file` compares a duplicate's signature with the stored/batch one, bumps `meta.usage_conflicts`, never touches the bucket (a NULL stored sig = unknown, no conflict); :1351/:1379 `status()` / `--json` field `usage_conflicts`; :1453 text shown only when non-zero.
- Tests: `test_usage_signature_conflicts_counted_but_bucket_unchanged` (identical dups: 0; differing across scans and within one batch: 2; buckets unchanged; status text), `test_old_local_sqlite_without_sig_column_is_upgraded`. Existing housekeeping test adjusted to name the seen columns.

## Issue 2 - first-sight skip offset
- limits_lib.py:653 `_line_boundary()`, used at :728: offset = just after the last newline at or before size (0 if none/empty); an OSError retries next scan.
- Related fix at :732: the no-change check now compares the current size with the recorded `size` column (was `offset`), otherwise a skipped file with a partial tail would be reopened every scan and lose its `skipped` flag.
- Test: `test_first_sight_skip_resumes_on_a_line_boundary` (partial last line, empty file, no reopen when unchanged, completed line counted after append).

## Issue 3 - bearer over plain http
- limits_lib.py:771 `INSECURE_URL`, :823 `_insecure_url()` (http and host not 127.0.0.1/::1/localhost); push :1064 and pull :1258 raise `RelayError("insecure_relay_url")` before any request, so the error is recorded in meta (`last_error` / `last_pull_error`) and shown by status. Proxies untouched; https unaffected.
- Tests: `test_bearer_not_sent_over_plain_http_to_a_remote_host` (opener never called, push and pull error, status shows it, data stays dirty, host matrix), `test_http_loopback_relay_still_works`.

## Issue 4
Docstring sentence in `scan()` (limits_lib.py:696): in-place truncate-then-regrow is a known undetected limitation. No code change.

## Spec
architecture.md §2.2: `seen(... sig)`, first-wins plus conflict counter, line-boundary offset at first-sight skip, known limitation; §2.3: `insecure_relay_url` bullet.

## Suites
- `--module unit_limits_lib`: 64 tests OK (was 59).
- Full suite: 3406 tests OK (skipped=4); was 3401.
