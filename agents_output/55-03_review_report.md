# Review Report - 55-03 limits_lib and claude-limits CLI

## Verdict: PASS

No BLOCKER or HIGH issues. 0 MEDIUM, 4 LOW.

Verified: py_compile of all changed files is clean. `--module unit_limits_lib` ran 59 tests, OK. Full suite ran 3401 tests, OK (skipped=4). git status shows only the expected files after the mutation runs (lib restored byte-identical via cp backup, `cmp` confirmed).

## Completeness Check
- limits_lib (paths, machine, account, PRICING/price, scanner, push, pull, status): met.
- CLI sync/scan/push/pull/status, with report as an exit-2 stub: met. `sync --quiet` is wrapped in a BaseException catch and stdout/stderr redirection, so it exits 0 and prints nothing.
- Tests registered as `unit_limits_lib`, with the CLAUDE_LIMITS_STATE_DIR isolation line: met.
- The task's dry-run on real data is the implementer's item; I did not repeat it (the reviewer rules forbid reading the real roots).

## Findings by area
1. **Privacy.** Bucket keys are built field by field (counts, ids, cleaned model, entrypoint, `project_name` basename, worktree maps to the repo). No record dict is copied. Token handling: `_request` raises `RelayError` with `from None` and a redacted text, so no Request or header is ever in a repr or exception. Redirects are refused. The token is not in status, `--json` or the log. Integration run: the token was absent from the state dir and server log, and SECRETMARK (in content and in the cwd prefix) was absent from local.sqlite, mirror.sqlite and the relay DB.
2. **Counting.**
   - Dedupe is first-wins by `message.id` across records, files and rescans: the batch-local `taken` set, the `seen` table and the 45-day guard all hold.
   - Backfill skip stores offset = size. A later append is read only from that offset (the code path is `row` set, so the offset comes from the row). Restart happens on an inode change or a shrink.
   - Partial trailing lines are held back. The per-file commit, `cache_write_other`, `web_searches`, variants, `isSidechain` and 300 s flooring are all correct.
3. **Push.**
   - The offset advances only after `_request` returns 200.
   - Truncation takes the same `samples.lock` flock as the sampler, then re-checks inode and size under the lock.
   - The dirty clear is guarded by `version = sent`.
   - The 20-batch cap yields "partial".
   - Errors are stored in meta.
   - The sync lock is non-blocking.
4. **Pull/mirror.** Paging, cursor commit per page, INSERT OR REPLACE semantics, and a guard against a stuck cursor are all correct.
5. **Pricing.** Every number matches brd F7. Fast cache classes are the standard multiplier times the fast input price (opus fast cache_read = 0.40). `-us` applies to the token classes only; web search is flat. An unknown model, or a variant with no tier for that model, returns None.
6. **Stdlib / 3.9.** Only stdlib imports, with the tomli fallback. No match statements or runtime `X | Y` unions (`from __future__ import annotations` is in use). No 3.9 interpreter is available here (only 3.12), so this is a read-through, not a run.
7. **Integration against the real relay app** (localhost 127.0.0.1:18755, temp DB, no bot token so FakeTelegramBackend, uvicorn launcher in scratchpad, two installations bound to user 77 via sqlite). Fixture: 1 transcript with 3 assistant messages (one duplicate id record, a user record containing the marker, fast variant, cache_write_other), plus 3 outbox lines.
   - `sync`: 3 new messages in 3 buckets; push of 3 samples and 3 buckets in 1 batch. rc 0. Relay rows matched the expected counts (cache_write_other=5, variant fast, project `myproj`).
   - Second `sync`: no-op (0 read, 0 batches).
   - Forced replay (spool offset reset, buckets marked dirty): the relay still holds 3 samples, and bucket seqs are unchanged (4, 5, 6), so duplicates and unchanged buckets are no-ops.
   - Append of one message, then `sync`: only the new bucket was pushed, and a new seq (7) was assigned.
   - `pull`: 1 page, cursor 7. A re-pull is a no-op. Installation B (same bound user) pulled all 4 buckets and 3 samples. The mirror rows equal the relay rows (True for both mirrors).
   - Wrong token: `HTTP 401 {"detail":"invalid_token"}`, rc 1, recorded in the mirror meta and status. Server down: `Connection refused`, rc 1. `sync --quiet` against a down server: rc 0, no output. The token appears in no file.
   - The server was killed and all temp dirs deleted.
8. **Mutations** (cp backup, run, restore). Each was caught:
   - `cache_write_other` with no subtraction: caught (2 tests).
   - Fast-mode cache priced at the standard price: caught.
   - `-us` multiplier on web_searches: caught.
   - 20-batch cap raised to 2000: caught.
   - Mirror INSERT OR IGNORE instead of REPLACE: caught.
   - Haiku long threshold `>` changed to `>=`: caught.
   - No 300 s floor: caught (4 tests).

## Issues Found

### Issue 1: [LOW]
- **File:** .claude/hooks/limits_lib.py, `_scan_file` (first-wins dedupe)
- **Problem:** A message id that is streamed in several records with growing usage counts only the first record. This follows the spec ("skip if id in seen"), but it can undercount output tokens.
- **Fix:** Confirm with the data (brd F5/F6) that the first record is complete. Otherwise this is a spec change for a later task.

### Issue 2: [LOW]
- **File:** limits_lib.py, scan, first-sight skip
- **Problem:** A skipped file records offset = size even if the last line is partial, so the first later append starts mid-line. The fragment is unparseable and dropped, so at most one record is lost.
- **Fix:** Optional: set the offset to the last newline.

### Issue 3: [LOW]
- **File:** limits_lib.py, `_OPENER`
- **Problem:** The default ProxyHandler honours `http_proxy`/`https_proxy`, so the bearer would transit a proxy for a plain-http relay URL.
- **Fix:** Optional: build the opener with an empty ProxyHandler, or document it.

### Issue 4: [LOW]
- **File:** limits_lib.py, `scan()`
- **Problem:** A file that is truncated in place and then regrown beyond its old offset before the next scan is not detected. The spec only restarts on a shrink.
- **Fix:** Accepted limitation; no change needed.

## Code Quality Notes
Tests exercise the real code against a localhost fake relay. Assertions are meaningful (all seven mutations above were caught). `_read_outbox` returns an unused `_start`. The status line for a down server prints "0 batches", which is a little confusing but not wrong.

## Questions for User
None.
