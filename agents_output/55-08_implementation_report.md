# Implementation Report - 55-08 A second subscription in its own config dir

Result: PASS. No blockers. `install.sh` was not run (invariant 2); nothing outside temp dirs was touched; nothing committed.

## Files changed
- `.claude/statusline/limits_sampler.py`: inert rule rev 3 (`~/.claude/statusline` or `$CLAUDE_CONFIG_DIR/statusline`); gate becomes `{"by_account_file": {path: {values, written_at}}}` (re-read inside the lock, other entries kept, old format or corrupt reads as empty, `.claude.json` not read by the gate); new `_account_file`, `_projects_dir`, `_gate_entries`, `_roots_list`, `_find_root`, `_register_root`; `observe` registers the root before the `rate_limits` check.
- `.claude/hooks/limits_lib.py`: `Paths.roots_json`; registry helpers `read_roots`, `register_root`, `_expire_roots` (called from `_housekeep`, 45 days), `scan_roots`, `_roots_list`, `_own_pair`, `_under`; `scan()` covers every root, with the account read once per root, rev 3 forgetting, own pair registered each scan, and a new `roots` key in the summary; `status()` adds `roots`, `roots_warning` and the new `sampler_installed` rule; `_newest_sample_at` reads the new gate format; `format_status` prints one `transcripts` line per root plus a `warning` line; `format_scan` mentions the root count when more than 1.
- `docs/limits-tracking.md`: new section "A second subscription" (profile, first run, statusLine, check, report, limits) plus updates to the gate, local state, status, identity, troubleshooting and sections list. `~` and `$HOME` are not expanded in profile values (only `${var}` from `[vars]`), so the guide shows an absolute path.
- `.claude/statusline/test_limits_sampler.py`: 42 to 60 tests (below).
- `tests/test_unit_limits_lib.py`: new `TestSeveralRoots` (16 tests). The file was already registered in `run_all_tests.py`, so no runner change.
- `tasks/55_limits_tracking/opportunities.md`: appended "Found in 55-08".

## Scope items and tests
Sampler tests, in `.claude/statusline/test_limits_sampler.py`:
- **Activation.**
  - `TestLocation.test_shared_install_active_under_config_dir`.
  - `test_config_dir_own_install_active_under_temp_home`.
  - `test_copy_in_another_config_dir_is_inert`.
  - `TestInertRepoCopy.test_repo_copy_writes_nothing_with_config_dir`: subprocess run of `statusline.py`, nothing under the temp HOME. The existing `test_repo_copy_writes_nothing_under_home` is unchanged.
- **Gate** (`TestGatePerAccountFile`).
  - `test_two_account_files_same_values_both_sampled`.
  - `test_alternating_values_then_identical_refresh_is_suppressed`.
  - `test_rewriting_one_entry_keeps_the_others`.
  - `test_old_format_reads_as_empty`.
  - `test_corrupt_or_odd_gate_is_swallowed`.
  - `test_gate_does_not_read_the_account_file`.
- **Registration** (`TestRootRegistration`).
  - `test_first_refresh_without_rate_limits_registers_the_pair`.
  - `test_second_refresh_within_a_day_does_not_rewrite`.
  - `test_after_a_day_last_seen_is_refreshed`.
  - `test_two_pairs_back_to_back_both_survive`.
  - `test_corrupt_registry_is_rewritten_and_raises_nothing`.
  - Also `test_paths_follow_config_dir_without_overrides`, `test_unwritable_state_dir_raises_nothing` and `test_roots_registered_before_the_session_check_but_not_for_other_providers`.

Library tests, in `tests/test_unit_limits_lib.py::TestSeveralRoots`:
- **Cross-check, sampler vs lib.** `test_sampler_and_lib_share_one_format` and `test_sampler_registers_the_same_pair_the_lib_would`. `test_registry_missing_or_corrupt_reads_empty` and `test_register_rule_one_day_and_back_to_back_pairs` pin the lib helpers.
- **Scan.**
  - `test_two_roots_tag_each_roots_account`.
  - `test_scan_from_the_other_root_does_not_forget_the_default_root`: the regression. The next default scan has new=0, read=0, messages=0 and removed=0.
  - `test_unlistable_root_forgets_nothing`.
  - `test_file_under_no_current_root_is_forgotten`.
  - `test_symlinked_projects_are_scanned_once`: messages counted once, and the smallest `projects_dir` string is kept.
  - `test_status_warns_when_shared_transcripts_have_two_accounts`.
  - `test_expired_registry_entry_is_dropped_and_not_scanned`.
  - `test_scan_registers_its_own_pair`.
- **Status.**
  - `test_status_lists_roots_with_accounts_and_counts`: also asserts the old keys `account` and `projects_dir`.
  - `test_status_before_any_scan_lists_own_root`: status creates nothing.
  - `test_sampler_installed_for_the_shared_install`.
- **Privacy.** `test_no_root_path_reaches_a_pushed_sample_or_bucket`. The existing push and privacy tests pass.
- **Budget.** The existing `TestBudget` tests now run with the registry present. The common-case test asserts that `roots.json` exists. Bounds are unchanged (the 10 ms fallback is asserted; 2 ms and 5 ms are the targets).
- A mutation check (forgetting everything not found) failed `test_unlistable_root_forgets_nothing` as expected.

## Suite results
- Statusline: before 247. After, 9 files, 265 tests (sampler file 42 to 60, +18). Every file is OK except 3 failures that are time-of-day dependent and unrelated: `test_ccr_quota.RenderTest.test_render_claude_lg_line`, and `test_glm_quota.EndToEndTest.test_fresh_cache_renders_credit_quota` and `test_expired_cache_offline_serves_stale`. They see a "PEAK HOURS" prefix in the line at about 08:00 local. I did not touch `statusline.py`, and I could not run a baseline without a stash (forbidden). Recorded in opportunities.
- Hooks: before 3471 OK (skipped=4). After `python3 tests/run_all_tests.py`: 3487 tests, OK (skipped=4), exit 0, 358 s (+16).

## Sampler budget (1000 calls, registry present)
- Common case (no write, no spawn): 0.028 to 0.029 ms/call, against the 2 ms target.
- Write case (session, sample, gate): 0.235 to 0.240 ms/call, against the 5 ms target.

## Existing tests edited, and why
- `test_limits_sampler.py`:
  - `TestFields.test_missing_rate_limits_inert`, `test_missing_session_id_inert` and `test_non_numeric_pcts_inert` asserted that the state dir does not exist. Registration before the `rate_limits` check (spec) now creates `roots.json` and `samples.lock`. They now call a new `assertNoSampleState`, which allows only those two names. No sample, session or gate file is allowed.
  - `TestLocation.test_config_dir_variant`: the shared `~/.claude/statusline` copy is now active under `CLAUDE_CONFIG_DIR` (rev 3), so its `assertFalse` became `assertTrue`.
- `test_unit_limits_lib.py`:
  - `LimitsCase` env now also sets `HOME` to a temp dir. `status()` now looks at `~/.claude/statusline`, and the real one on this machine would flip `sampler_installed`.
  - `TestScanner.test_missing_root_forgets_nothing`: the default root is now registered by the first scan, so the second scan still lists it. Expected `files` goes from 0 to 1, with tracked=1 and removed=0.
  - `TestStatus.test_fields`: the `sampler.json` fixture moved to the new gate format.

## Deviations from architecture §2.7
None.

Small choices:
- Registry entries must have absolute `projects_dir`/`account_file` strings and a numeric `last_seen`, otherwise they are ignored. Sampler and lib both use `abspath`.
- `scan()` also ignores registry entries older than 45 days when building roots, as well as dropping them in `_housekeep`, so an expired root is not scanned even in the scan that drops it.
- Files tracked under a root string dropped as a realpath duplicate count as "under no current root" and are forgotten. They are re-found under the kept root, and the `seen` table prevents double counting.
- `status()` counts files per root by path prefix, and creates nothing (no registration).
- `roots_warning` considers own pair plus unexpired registered pairs, grouped by realpath.

## BLOCKERS
None.

## opportunities.md, "Found in 55-08"
- Two config dirs on the same account sample twice (gate keyed by file, not account).
- `sampler.json` entries are never pruned.
- Registry entries of deleted config dirs live until the 45-day expiry.
- The 3 time-of-day dependent statusline tests.
