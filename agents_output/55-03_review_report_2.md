# Review pass 2 - 55-03 (scanner, push, pull, CLI)

Verdict: PASS. 0 critical, 0 high, 0 medium, 3 LOW (none blocking).

## Suites
- py_compile limits_lib.py OK. `--module unit_limits_lib`: 64 tests OK.
- Full `run_all_tests.py`: Ran 3406, OK (skipped=4).
- Perf test, 50.0 MB / 50 files / 9231 messages: first scan 0.64 s; incremental no-op sync 52 ms (< 1 s).
- Repo untouched by my work (git status identical to start); mutations were run in a scratch copy of the three files, so no repo file was ever mutated.

## Issue 1 (usage drift) - fixed
Verified with a scratch script (/tmp/.../rv/chk.py) and a pre-fix database (seen without `sig`, files with `skipped`, meta):
- ALTER ran on open; old row `m1` (NULL sig) re-seen with different usage: no conflict; bucket unchanged.
- `m7` first, then differing, identical, differing duplicates in one batch: conflicts = 2, bucket keeps first usage (5). Differing duplicate appended in a later scan: 3. Identical duplicates never count.
Spec text matches code.

## Issue 2 (line-boundary offset + size-based "nothing new") - fixed, size comparison is correct
Checks (all PASS): (a) append reads only the new record (messages=1, read=1); no-op reads 0. (b) shrink restarts (restarted=1, no double count); inode change restarts, only unseen ids counted; same-size new inode is re-read (inode check precedes the size shortcut) with no double count. (c) partial trailing line not counted, counted exactly once when completed, nothing after. (d) size == recorded size with offset < size: read=0 on repeated scans, both for a normal file and a first-sight-skipped file (skipped flag kept). Skip offset = end of last full line (size 201, offset 181 on a line + 20 byte partial). (e) 52 ms. (f) 37 MB single file: append scan 32 ms, no-op with partial tail 33 ms, no-op after a 37 MB skipped copy 33 ms; no path re-reads a large file. `_line_boundary` reads backwards in chunks, only on first sight.
Residual (existing, documented): same-size in-place rewrite or truncate-regrow is undetected; size comparison does not add to this beyond the old offset compare.

## Issue 3 (bearer over http) - fixed
`_insecure_url` is checked in push and pull before any request object is built; verified with patched `_OPENER` and `urllib.request.Request` against http://relay.example.com: neither called, both return `insecure_relay_url`, status JSON has no token. Matrix: https, 127.0.0.1, [::1], localhost, LOCALHOST unaffected; refused: localhost.evil.com, 127.0.0.1.nip.io, 127.0.0.1@evil.com, evil.com#@127.0.0.1, 127.1, `localhost.`, 0.0.0.0, [::ffff:127.0.0.1], HTTP:// remote. Hostname is parsed by urlsplit, exact match, so suffix tricks are refused. (`localhost.` and IPv4-mapped loopback are refused as well; harmless over-strictness.)

## Mutation tests (scratch copy; each restored from orig.py, diff vs repo = identical)
- M1a identical dup counts: killed. M1b NULL sig counts: killed. M1d guarded ALTER removed: killed.
- M2a offset = size at first sight: killed. M2b compare offset instead of size: killed (first_sight_skip test).
- M3a never insecure, M3c pull check removed, M3d push check removed: killed.
- M3b allowlist widened with "localhost.evil.com": SURVIVED (LOW-1).

## Issues
LOW-1 (test gap): the host matrix in `test_bearer_not_sent_over_plain_http_to_a_remote_host` (tests/test_unit_limits_lib.py ~L1011) has no look-alike hosts. Add `http://localhost.evil.com`, `http://127.0.0.1.nip.io`, `http://127.0.0.1@evil.com` as refused cases.
LOW-2 (counter semantics): `usage_conflicts` is recounted when a file is re-read from 0 (inode change or shrink, or crash re-read): chk2.py shows 1 -> 2 after the same differing duplicate pair is re-read with no new data. The spec says "counts once per record". Either say "per read of the record" in architecture.md section 2.2 or accept; it only inflates a diagnostic and never touches buckets.
LOW-3 (spec precision): architecture.md section 2.2 (a) the `files(...)` bullet still omits the `skipped` column the code uses; (b) the "known limitation" line sits under "6. Housekeeping" though it belongs to step 2 (incremental read); (c) the size-based "nothing new" rule (skip when (dev, ino) and size equal the recorded ones) is not stated in step 2, which still reads as an offset rule.

No privacy, counting or push/pull regression found; token appears in no status or error text.
