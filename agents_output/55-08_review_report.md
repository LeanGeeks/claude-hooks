# Review Report - 55-08 A second subscription in its own config dir

## Verdict: PASS

No BLOCKER or HIGH findings. 0 HIGH, 2 MEDIUM, 2 LOW. The code matches architecture 2.7, and the tree is as I found it.

## Compile and import
`python3 -m py_compile` on `limits_lib.py` and `limits_sampler.py`: OK. Both modules are imported by their test suites.

## Completeness check (against the task file)
- **Inert rule rev 3: met.**
  - `limits_sampler.py` `_is_installed_copy` accepts `~/.claude/statusline`, and `$CLAUDE_CONFIG_DIR/statusline` when the variable is set.
  - Manual run of the repo `statusline.py` under a temp `HOME`, with and without `CLAUDE_CONFIG_DIR`: nothing was written.
  - The subprocess tests cover it, and the mutations below kill them.
- **Gate per account file: met.**
  - `{"by_account_file": {path: {values, written_at}}}`, re-read inside the lock, other entries kept.
  - An old format or a corrupt file reads as empty. The gate never opens `.claude.json`; the account is read only when a line is written.
  - `_newest_sample_at` in the lib reads the new format.
- **Registration: met.**
  - It runs after the provider guard and before the `rate_limits` check, wrapped in `try/except`.
  - It writes under `samples.lock`, with a re-read inside the lock, and only when the pair is missing or more than 1 day stale (`<= 86400` returns).
  - The lib helper `register_root` has the same rule. `_roots_list` is the same validator in both. Both write `{"roots": [...]}` atomically.
  - 45-day expiry is in `_housekeep` via `_expire_roots`. `scan_roots` also skips expired entries.
  - A corrupt or missing registry reads as empty.
- **`scan()` over every root: met.**
  - The roots are the own pair plus the registered ones, deduplicated by `realpath(projects_dir)`. `sorted(pairs)` with `setdefault` keeps the smallest `projects_dir` string.
  - The account is read once per root. The scan registers its own pair. The summary keys are kept, and `roots` was added.
- **Forgetting (limits_lib.py, around L885-893): met.**
  - The expression is `path not in present and (under any listed root or under no current root)`.
  - A root that cannot be listed is not in `listed`, so it forgets nothing.
  - A scan with `paths()` at root B keeps the default root's files, as long as the default root is registered.
- **`status()`: met.**
  - `roots` carries `{projects_dir, account, files_tracked}`, and `roots_warning` appears for duplicates with different accounts.
  - `sampler_installed` checks both statusline dirs. `format_status` prints one transcripts line per root, and the warning.
  - The old keys `account` and `projects_dir` are kept.
- **Privacy: met.** Root paths live only in `roots.json` and the `files` table. `test_no_root_path_reaches_a_pushed_sample_or_bucket` checks post bodies and the buckets, seen and meta tables.
- **Guide: met.**
  - Profile values are not expanded. `_bash_quote` in `amux_spawn_lib.py` escapes `$` and `` ` ``, and `${var}` is resolved from `[vars]` only. So the absolute path advice is right.
  - The `statusLine` entry `{type: command, command: "python3 <dir>/statusline.py", refreshInterval: 30}` matches `install.sh:2851`.
  - The profile table form `[profile.X]` matches `profiles.example.toml`.
  - The identity and paths lines elsewhere are updated.
- **Constraints: met.** `statusline.py`, `limits_report.py`, `install.sh` and the relay are untouched.

## Findings

### 1. MEDIUM - test gap: the registry lock and the fresh re-read inside the lock are not tested in the lib
- **File:** `tests/test_unit_limits_lib.py` (`TestSeveralRoots`), against `.claude/hooks/limits_lib.py:581-612` (`register_root`).
- **Scenario:** Two mutants survived the whole lib suite. One removes the `_FileLock(p.samples_lock)` around the registry write. The other keeps the lock but uses the pre-lock snapshot instead of re-reading. A future edit could then lose a concurrent writer's entry (the scan and the sampler writing at once), and every test would stay green.
- **Fix:** Add a test like the sampler's `test_gate_read_append_and_write_are_under_the_lock`, which holds `samples.lock` from a second fd or process and asserts that `register_root` blocks. Or interleave: a patched `read_roots` that adds another pair between the outer read and the lock, then assert both pairs survive.

### 2. MEDIUM - test gap: the sampler's registry write is not asserted to be under the lock
- **File:** `.claude/statusline/test_limits_sampler.py` (`TestRootRegistration`), against `limits_sampler.py` `_register_root`.
- **Scenario:** The mutant that removes `with _Lock(state):` around the registry write survived all 60 sampler tests. The re-read mutant was killed by `test_two_pairs_back_to_back_both_survive`, but the lock itself is not pinned, and the lock is what makes the re-read atomic against another writer.
- **Fix:** Mirror the existing gate-lock test: hold the lock, call `_register_root` in a thread or subprocess, and assert that it waits.

### 3. LOW - a lost or corrupt registry makes a scan from another root forget the default root's files
- **File:** `limits_lib.py:885-893`.
- **Scenario:** `roots.json` is deleted or corrupt. A scan whose `paths()` points at root B then has only B as a root, so the default root's tracked files are under no current root and are forgotten. A later default scan re-finds them as `new` and re-reads them. The `seen` table prevents double counting, so this costs time, not accuracy. It is the spec's rule ("under no current root"), so I am only recording it.
- **Fix (optional):** None required. A guide note could say that scans from other environments are safe once every dir has registered.

### 4. LOW - the implementer's diffstat figure
The implementer reported a 970-line insertion total. At review time `git diff --stat` shows 977 insertions, 61 deletions across 9 files. The two files I mutated were restored from a `cp` backup and verified by md5 against their pre-mutation state. I did not find a code difference. A doc, task or state file may have been touched after the report; the orchestrator may want to re-check before committing.

## Mutation results
Each mutant was applied from a `cp` backup and restored afterwards. `md5sum -c` confirmed that both files were back, and the final `git status` and `git diff --stat` are as found. The suites were `tests/test_unit_limits_lib.py` (80 tests) and `.claude/statusline/test_limits_sampler.py` (60 tests).

| Mutant | Result |
|---|---|
| Forgetting: drop the "listed root" condition | KILLED (`test_unlistable_root_forgets_nothing`) |
| Forgetting: never forget a file under no current root | KILLED (`test_file_under_no_current_root_is_forgotten`) |
| Scan uses only its own root | KILLED (7 tests, incl. the regression test for forgetting from another root) |
| Dedup keeps the largest `projects_dir` | KILLED (`test_symlinked_projects_are_scanned_once`) |
| Lib `register_root` without the lock | SURVIVED (finding 1) |
| Lib `register_root` without the fresh re-read | SURVIVED (finding 1) |
| No 45-day expiry in `_housekeep` | KILLED |
| Scan ignores the expiry cutoff | KILLED |
| Gate keyed on a constant | KILLED (3) |
| Gate write drops the other entries | KILLED (3) |
| Old-format gate accepted | KILLED (`test_old_format_reads_as_empty`) |
| Inert: always active | KILLED (5, incl. the subprocess tests) |
| Inert: ignore `$CLAUDE_CONFIG_DIR/statusline` | KILLED (3) |
| Inert: drop `~/.claude/statusline` (rev 2) | KILLED (5) |
| Sampler registry without the lock | SURVIVED (finding 2) |
| Sampler registry without the re-read | KILLED (`test_two_pairs_back_to_back_both_survive`) |
| Sampler registry always rewrites | KILLED |
| Registration after the `rate_limits` check | KILLED (10) |

The forgetting, gate-key and inert-rule fixes are all pinned. The registry's lock and merge are pinned only for the sampler's re-read.

## Suite results
- **Statusline:** 9 files, 265 tests (247 at baseline, +18 in `test_limits_sampler.py`).
  - `test_limits_sampler.py`: 60 OK. The other files are OK except the 3 failures in the next section.
- **Hooks:** `python3 tests/run_all_tests.py` exited 0. I piped it through `tail`, so I did not capture the totals line; the implementer reported 3487 OK (skipped=4). `tests/test_unit_limits_lib.py` alone: 80 OK.

## The 3 statusline failures: unrelated and time-dependent
- I extracted HEAD's `.claude/statusline` with `git archive`. At 07:53 CET (06:53 UTC, a Friday), `test_ccr_quota.py` and `test_glm_quota.py` failed identically at HEAD and in the working tree.
  - `test_ccr_quota.py`: 1 failure, `test_render_claude_lg_line`. `test_glm_quota.py`: 2 failures, `test_expired_cache_offline_serves_stale` and `test_fresh_cache_renders_credit_quota`.
  - The failing output is `🔥 PEAK HOURS | GLM-4.7 plan | ...`, where the tests expect a line that starts with `GLM-4.7 plan`.
- The clock logic is `zai_peak_state` in `.claude/statusline/statusline.py` (around L1012-1046), with `_ZAI_PEAK_START_UTC_HOUR=6`, `_ZAI_PEAK_END_UTC_HOUR=10` and `_ZAI_PEAK_WARN_SECONDS=3600`.
  - It reads `time.time()` in UTC. A weekday (`dt.weekday() < 5`) between 06:00 and 10:00 UTC is peak. The "peak starting" warning shows within 1 hour before.
  - The tests do not pin the clock, so they fail whenever they run in that window.
- Confirmation: running HEAD's `test_ccr_quota.py` with `time.time` forced to a Saturday 12:00 UTC gives 26 OK.
  - The glm tests run `statusline.py` in a subprocess, so a patched `time.time` does not reach them. They fail at HEAD in the same way as in the working tree, with the same `PEAK HOURS` output.
- These failures are not caused by 55-08, which does not touch `statusline.py`. Re-run after 10:00 UTC, or on a weekend, to see them green.
