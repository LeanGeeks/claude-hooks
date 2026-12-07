# Implementation Report - 55-03 `limits_lib` and the `claude-limits` CLI: scan, push, pull, status

## Summary

Added `.claude/hooks/limits_lib.py` (stdlib only). It covers paths and identity, `PRICING` with `price()`, the local store and the incremental transcript scanner (architecture 2.2), push (2.3), pull and the mirror (2.4), and `status()` (2.6). Added the `claude-limits` CLI with `sync`, `scan`, `push`, `pull`, `status [--json]` and a `report` stub that exits 2. Added 59 tests in `tests/test_unit_limits_lib.py` against a fake localhost relay with the 55-01 semantics. The read-only dry run on h02's real transcripts matches brd F5/F6 to within 2–4 %, and the remaining gap is explained by the 7-day window moving.

## Files Created

- `.claude/hooks/limits_lib.py` — the library (public API listed in its docstring).
- `.claude/bin/claude-limits` (mode 100755) — argparse wrapper. It puts `.claude/hooks` (repo) or `~/.claude/hooks` (installed) on `sys.path`, as `questions-listen` does.
- `tests/test_unit_limits_lib.py` — 59 tests; the fake relay, synthetic transcripts and the 50 MB perf corpus are built in temp dirs.

## Files Modified

- `tests/run_all_tests.py` — one `TEST_MODULES` entry (`unit_limits_lib`) and one isolation line, `os.environ.setdefault("CLAUDE_LIMITS_STATE_DIR", ...)`. Nothing else changed.

Not touched: `install.sh`, `.claude/statusline/` (the tests only import `limits_sampler.py`), `relay-server/`, `tasks/` (the `state.md` modification was already in the tree), and `tasks/28_agent_runtime_telemetry/`.

## Verification

- **Compile/import: PASS.**
  - `py_compile` passes on the lib, the CLI and the tests, and the CLI loads with `limits_lib` resolved.
  - Both new files parse under `feature_version=(3, 9)`.
  - `unit_python_compat` passes: `tomllib` is guarded with a `tomli` fallback, and the lib has `from __future__ import annotations`.
- **Tests:**
  - `python3 tests/run_all_tests.py`: **Ran 3401 tests in 323.6 s, OK (skipped=4)**, exit 0. That is the 3342 baseline plus 59 new. It ran in the foreground; the harness moved it to the background after 180 s, and I waited on its exit without polling `pgrep`.
  - `python3 tests/run_all_tests.py --module unit_limits_lib`: **Ran 59 tests, OK**, about 18.5 s, run several times.
- **Mutation check:**
  - I applied 20 mutations to a `cp` backup of the lib, never with git, and confirmed the file was byte-identical (`cmp`) after each batch.
  - Every mutation is now caught. Covered: the version check on ack, the `seen` lookup, a full-cwd project, redaction, following redirects, the restart on shrink, the backfill skip, the partial-line wait, the truncation checks, the 1 MiB threshold, the outbox inode restart, skipping malformed lines, pruning `seen` too early, the cursor not stored, the lock ignored, `isSidechain` ignored, and the 45-day guard.
  - The first batch let three through, and each exposed a weak test, which I fixed:
    - **Redirects:** urllib refuses a 307 on POST by itself, so the test now also uses a 302 on POST and redirects on GET.
    - **Partial line:** the test now puts a complete line and a partial line in the same read.
    - **Small outbox:** the test now pins that an outbox under 1 MiB is sent but not truncated.
- **Installed (install.sh re-run): not applicable.** Never run, per the task's overrides.
- **No real state written.**
  - `~/.local/state/claude-limits` is absent before and after the tests and the dry run.
  - Every test sets all `CLAUDE_LIMITS_*` overrides and `CLAUDE_CONFIG_DIR` to temp paths; the CLI subprocesses also get a temp `HOME`.
  - Network traffic is limited to the fake relay on 127.0.0.1, plus one closed 127.0.0.1 port for the connection-refused case.

### Performance (synthetic 50 MB, in the suite)

- **Corpus:** 50.0 MB in 50 files (40 main, 10 sub-agent), 9,231 messages, each written as 3 assistant records plus a user record. The scan touched about 8,470 buckets.
- **Full scan: 0.57 s** (budget 10 s).
- **Incremental no-op sync** (scan plus push with nothing pending, fake relay configured): **50 ms** (budget 1 s).
- Repeat runs: 0.57–0.58 s and 50–55 ms. The test prints a `[55-03 perf]` line to stderr.

### Dry run on the real data (read-only)

- **Setup.** Run 2026-12-03T18:39:46Z with `CLAUDE_LIMITS_STATE_DIR` set to a fresh temp dir under the scratchpad and `CLAUDE_LIMITS_RELAY_CONFIG` pointing at a file that does not exist. Transcript root: the real `~/.claude/projects`; no other override.
- **Scope.** Only `claude-limits scan` (three times) and `status --json` ran against it. The temp dir was deleted afterwards. No content was printed; only the counts below.

**Wall time:**

| Run | Wall | Peak RSS | Notes |
|---|---|---|---|
| First scan (8-day backfill) | 1.98 s | 44.7 MB | 1.92 s inside the scan; it logged its own wall time to `sync.log`, as §9 asks |
| Incremental scans (×2) | 0.08 s and 0.09 s | 26.8 MB | 0.01 s inside the scan |

**Files:** 1,402 tracked; 797 skipped as older than the backfill; 605 read.

| Kind | Tracked | Of which skipped |
|---|---|---|
| main | 818 | 625 |
| sub-agent | 584 | 172 |

**Messages and buckets:**

- 19,694 messages over the 8-day horizon, in 1,122 buckets (739 in the last 7 days). The buckets span 2026-11-25T18:45Z to 2026-12-03T18:35Z.
- `seen` rows equal counted messages (19,694), so nothing was double counted.
- One account; 6 distinct projects; every entrypoint is `cli`.
- Per UTC day the data is bursty: about 1.6k–4.9k calls on Nov 25–26, Nov 30–Dec 1 and Dec 3, and under 100 on the days in between. That is why the 8th day adds so many messages.

**7-day totals by model** (bucket_start ≥ now − 7 d; cache_write_other and web_searches are 0 in every row):

| model | messages | input | output | cache_read | cache_write_5m | cache_write_1h |
|---|---|---|---|---|---|---|
| claude-haiku-5-5 | 343 | 688 | 256,816 | 17,706,137 | 3,663,097 | 0 |
| claude-opus-5-5 | 6,641 | 14,102 | 6,176,183 | 1,547,742,988 | 4,199,620 | 15,450,568 |
| claude-sonnet-5-5 | 6,642 | 13,436 | 5,684,546 | 775,114,616 | 25,155,110 | 9,937,391 |

**By kind** (7 d):

| kind | messages | input | output | cache_read | cache_write_5m | cache_write_1h |
|---|---|---|---|---|---|---|
| main | 6,648 | 14,230 | 5,806,466 | 1,417,953,379 | 0 | 25,387,959 |
| sub-agent | 6,978 | 13,996 | 6,311,079 | 922,610,362 | 33,017,827 | 0 |

**By model × kind** (7 d): messages, then 5 m / 1 h writes.

- Opus: main 5,615 (0 / 15,450,568); sub-agent 1,026 (4,199,620 / 0).
- Sonnet: main 1,033 (0 / 9,937,391); sub-agent 5,609 (25,155,110 / 0).
- Haiku: sub-agent only, 343 (3,663,097 / 0).

**Variants** (7 d): `standard` 13,620 and `long` 6 (Haiku prompts over 100 k). There are no `fast` and no `-us` variants.

**Spot check against brd F5/F6:**

| brd fact | Scoping | Dry run | Difference |
|---|---|---|---|
| F5: distinct calls in 7 days | 13,921 | 13,626 | −2.1 % |
| F5: main | 6,865 | 6,648 | −3.2 % |
| F5: sub-agent | 7,056 | 6,978 | −1.1 % |
| F6: main sessions wrote 1 h only | 26.4 M, no 5 m | 25.39 M, no 5 m | −3.8 % |
| F6: sub-agents wrote 5 m only | 32.5 M, no 1 h | 33.02 M, no 1 h | +1.6 % |

- **Why the numbers differ slightly.** The scoping measurement was taken earlier the same day. This run's 7-day window starts a few hours later, in the middle of a heavy day (2026-11-26: 4,522 calls). It drops that day's early hours and adds today's.
- **What matches exactly.** The models are Sonnet 5.5, Opus 5.5 and Haiku 5.5 (F5). The TTL is fully confounded with session type (F6). Every call was `speed: standard` (no `fast`) and `inference_geo: global` (no `-us`). No call used web search. `cache_write_other` is 0, so every write carried a TTL breakdown.
- **Timing.** F5's assistant-line read took 1.0 s for the week. The full first backfill here, including JSON parsing and SQLite over 8 days, took 1.9 s.

## Decisions

Ambiguities in the spec and how I resolved them:

1. **`files.skipped` column.** §2.2 lists `files(path, dev, ino, size, offset, mtime, kind)`; I added `skipped`. It is set when a file is recorded unread at first sight and cleared when a later append is read. `status` needs it for "files skipped as older than the backfill".
2. **Vanished transcripts.** Their `files` rows are forgotten, but their bucket counts stay. If the root cannot be listed at all, nothing is forgotten.
3. **`seen` pruning.** A row is deleted when `bucket_start + 300 <= now − 45 d`, not `bucket_start < now − 45 d`. The literal rule left a window of up to 300 s in which a re-read could count a record again; the mutation test confirms the difference.
4. **`version += 1`.** It is bumped once per bucket per file commit, not once per record. The ack check only needs it to change whenever the bucket changes.
5. **What a "batch" is.** One loop iteration, sending at most one samples POST (`buckets: []`) and one buckets POST, as §2.3 lays out. The cap is 20 iterations. If the cap is reached with data still pending, the result is `partial` (exit 0). With nothing pending, push sends no request at all.
6. **Outbox lines are validated on the client.**
   - Each line is rebuilt field by field with the relay's own rules: hex ids, `Z` timestamps at most 24 h ahead, bools, pct between 0 and 100 and not a bool, int `resets_at`.
   - A line that fails is skipped and counted (`meta.malformed_samples`, shown in `status`), so one bad line cannot block the queue behind a 422 forever.
   - Unknown fields are dropped. An invalid `cc_version` becomes null rather than losing the sample.
   - Bucket fields are sanitized to the relay's patterns at scan time. The model keeps only `[A-Za-z0-9._:\-\[\]]`, up to 64 characters. The entrypoint is lower-cased with other characters dropped, up to 32 characters; that is how I read "cut to `[a-z0-9_-]{1,32}`". Either value becomes `unknown` if nothing is left.
7. **The outbox inode is tracked** (`meta.spool_ino`). A new inode, or a file shorter than the offset, restarts reading at 0.
8. **Redirects are refused.** urllib would otherwise forward the `Authorization` header to the redirect target. Error texts are redacted (`[token]`) and capped at 300 characters, including any response body the relay echoes back.
9. **Exit codes.**
   - No relay config: `push`, `pull` and `sync` exit 1 and say "data stays queued"; `status` shows `no_relay` and "not configured".
   - `scan` and `push` on their own take `sync.lock` non-blocking and exit 1 if it is held. The spec only defines `sync`'s behaviour.
   - `pull` takes no lock. Its cursor only moves forward, and each page's upserts commit together with its cursor.
10. **`price(model, variant, cls)`** returns USD per million units for every count column, so the report can compute `Σ count × price / 10⁶` uniformly. For `web_searches` that is 10,000 (\$0.01 × 10⁶). `cache_write_other` is priced as a 5 m write.
    - Fast-mode cache classes keep their standard ratio to the input price ("cache multipliers on top"). Opus 5.5 fast is therefore 8 / 10 / 16 / 0.40 / 40, and Fable 5.2 fast is 16 / 20 / 32 / 0.40 / 80 (input / 5 m write / 1 h write / cache read / output).
    - The `-us` ×1.1 multiplier applies to the token classes only, not the flat per-request web-search price. brd F7 says "multiplies everything", but that sentence sits among token prices. 55-04 may want to confirm this; it changes nothing on h02, which made no web searches.
    - Model keys are matched as a prefix at a separator (`-`, `[`, `@`, `:`), longest match wins, so `claude-opus-5-5[1m]` matches.
    - Models not listed in brd F7 (Opus 5, Mythos and others) return None, so the report excludes them.
    - Model ids were confirmed from the local claude-api skill: `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-2`.
11. **Haiku `long` tier.** The prompt length is input + cache read + max(`cache_creation_input_tokens`, 5 m + 1 h), and the tier applies above 100,000. A sub-directory of a worktree also maps to the repo's basename.
12. **Mirror.**
    - `mirror.sqlite` holds `samples`, `buckets` and `meta`, using the relay's column names plus `installation_label`. `fresh` and `changed` are stored as 0/1, and `bucket_start` as RFC 3339 text.
    - `open_mirror()` and `mirror_upsert()` are public; `mirror_upsert` does not commit, so the caller does.
    - **For 55-04's dry run:** turn local bucket rows into export-shaped dicts with `limits_lib._bucket_item(row)`, add `installation_id`, `installation_label`, `machine`, `updated_at` and `seq`, then call `mirror_upsert`.
13. **Logging.** `sync.log` keeps the last 200 lines and records errors only, unless `-v` is given. The first-ever scan's line is always logged, because §9 wants the backfill wall time there.
14. **Newest sample age** in `status` comes from `sampler.json`'s `written_at`, which survives truncation of the outbox. Without that file it falls back to the `observed_at` of the outbox's last line.
15. **`report` dispatch.** `main()` passes `report` its raw argv before argparse runs. 55-04 therefore replaces only `cmd_report(argv) -> int` and builds its own option parser inside it.
16. **`sync --quiet`** sends stdout and stderr to `/dev/null` and catches everything, argparse errors included, so it always exits 0 silently. `--backfill-days` accepts a float ≥ 0.
17. **Paths and identity agree with the sampler.** `paths()`, `machine()` and `account()` re-implement `limits_sampler`'s rules with the same environment names, as architecture §2 asks for: "its own small copy". Tests assert that both give the same result on the same inputs.

## Blockers

None.

## Questions for User

None. Item 10's `-us` reading is flagged for 55-04; it has no effect on h02's data.
