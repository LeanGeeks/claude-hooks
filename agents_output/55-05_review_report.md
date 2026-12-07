# Review Report - 55-05 Installer feature `limits` and the operator guide

## Verdict: PASS

No BLOCKER or HIGH issues. 0 BLOCKER, 0 HIGH, 1 MEDIUM, 3 LOW.

Evidence: `bash -n install.sh` clean. `--module installer_limits`: 14 OK. `--module unit_installer`: 224 OK. Full `python3 tests/run_all_tests.py`: Ran 3471, OK (skipped=4), run twice (the first run's output was lost to a tail; the rerun to a log file shows the counts); no TestTrapHandlerAgainstRealBash flake. No ./install.sh run against the real HOME; sandbox HOMEs only (tests, plus one manual sandbox replay under the scratchpad).

## Completeness Check (architecture §5, §2, §6, §7, §8; brd D6, R6)

- Registry position (after `claude-history`, before `questions`): met (install.sh:120; `--list` test asserts the order).
- title / writes / default `install` / requires `statusline` / modules `limits_lib.py limits_report.py`: met, strings match §5 verbatim (install.sh:~989-994).
- REQUIRED_HOOKS + MODULE_OWNERS entries, startup assertion passes: met (every installer run starts cleanly; no "Registry:" error).
- Probe `~/.claude/bin/claude-limits`: met (`test_probe`).
- Install: sampler to `~/.claude/statusline/`, CLI to `~/.claude/bin/` +x, `~/.local/bin` symlink via `ext_symlink_add` with claude-history's exists-and-on-PATH rules, summary line names `claude-limits status`: met. No sync or network at install time: met.
- Uninstall removes sampler, CLI, symlink (`ext_symlink_remove`), the two modules by refcount; leaves `~/.local/state/claude-limits/` and says so: met (test + mutation).
- Closing import check covers the modules: met (`test_installer_import_check_covers_the_modules`; generic module closure picks them up through `feature_limits_modules`).
- Step 6 rule: no `crontab`/`systemctl`/`loginctl`/`tmux`/`ln -s` outside `ext_*` in the new code: met.
- Tests registered as `installer_limits`: met. `docs/limits-tracking.md` and `docs/installer.md`: met, see below.

## Judgement calls

**2. The two test_unit_installer.py hunks.**
- "10a" to "11a": harmless. The manifest persists sub-option ids (`FEATURE_SUBOPTION_STATES[$sopt]`, `.features.questions.options["questions-listen"]`), never numbers. The numeric labels exist only in the interactive selector. `grep` for `10a` in docs/, README and install.sh finds nothing. The only other hits are in the historical `tasks/29_installer_interactive/brd.md`, which describes the old numbering and is not user documentation. No doc update needed.
- Dropping limits' `requires` in the patched-order test: legitimate. That test moves `statusline` AFTER `epic-driver`. limits sits before epic-driver and requires statusline, so the registry-integrity check would reject the patched order for a reason unrelated to the test's subject (the same reason the test already strips epic-driver's own requires). limits does not touch `statusline.py` (it only `mkdir -p`s the dir and copies the sampler). The hunk does not mask a real ordering problem. The test still asserts the patched order really ran.

**3. Upgrade path.** Verified behaviourally in a sandbox: with `limits` removed from a manifest holding statusline, context-mcp and claude-history, `--yes` prints "Newly-offered features ... limits (default: install) ... --yes --with limits", installs nothing new, and leaves every recorded state identical; `--yes --with limits` installs only limits, and the others replay unchanged. The shipped tests cover the offered-not-installed and `--with limits` halves (`TestLimitsManifest`). The "others unchanged" half is not asserted (Issue 1).

**4. Installed-copy-is-active test.** Genuinely exercises the rev-2 realpath rule. The statusline subprocess env sets HOME and `CLAUDE_LIMITS_CLI` but NOT `CLAUDE_LIMITS_STATE_DIR` or `CLAUDE_CONFIG_DIR`, so the sampler must resolve `~/.claude/statusline` under the sandbox HOME. Mutation: appending `"-x"` to the realpath comparison in `limits_sampler.py` made `test_installed_statusline_writes_a_sample` fail; restored (sha256 verified). It also asserts baseline-only on first sight, one `fresh` row, and the detached `sync --quiet` going to the stub.

**5. docs/limits-tracking.md vs code.** Checked every option and default in `--help` for the CLI, `report`, `status` and `sync` (`--since/--from`, `--until/--to`, `--account`, `--meter`, `--interval` 60, `--tz` UTC, `--bootstrap` 500, `--seed` 0, `--json`, `--csv-intervals`, `--offline`, `--quiet/-q`, `--backfill-days` 8, `-v`). All match. The JSON `schema`/`kind`, `class_weights.wr15`, `collinearity`, `list_value`, "not separable", "not determined" and "insufficient data" strings exist in `limits_report.py`. The state-dir files, env vars, `insecure_relay_url`, the sync lock behaviour (a second sync exits 0), the peak definition (weekday 05-11 America/Los_Angeles), and the thresholds (3 days / 24 intervals / $1 / 2 days / 0.2 / 60 s LAG) all match code. Measured-vs-estimated matches §7 and the §6 Rev 2 items (union intervals, Bonferroni, gates, boundary placement). The privacy allowlist matches §4 and §8. Install steps match the task. Troubleshooting includes the "sessions in this checkout on h02 have no status line" finding, accurate against `.claude/settings.json` and opportunities.md. Nothing found that the code does not do (see LOW 2 and 3 for nits).

**6. docs/installer.md.** The count changed to "Thirteen features" (13 entries in FEATURES). The table row is correct and in registry position. The "What each feature writes" entry is accurate. The uninstall "never removes" list gained the state dir. Good.

## Issues Found

### Issue 1: [severity: MEDIUM]
- **File:** tests/test_installer_limits.py:`TestLimitsManifest._old_manifest_home` / `test_replay_offers_but_does_not_install`
- **Problem:** Task item 3 requires that a replay leaves every OTHER recorded feature unchanged. The fixture records only `statusline`, and neither replay test compares the other features' manifest states or installed files before and after. A regression where `--yes --with limits` re-prompts, skips, or uninstalls another recorded feature would pass. The behaviour is correct today (verified manually), but is unpinned.
- **Fix:** Seed the sandbox with at least two features (for example `statusline,claude-history`), snapshot `.features` states and the installed files' hashes, then assert them equal after both the bare `--yes` and the `--yes --with limits` runs, apart from the new `limits` entry.

### Issue 2: [severity: LOW]
- **File:** install.sh:~1031 (`chmod +x`) / tests
- **Problem:** Mutation: deleting `chmod +x "$claude_bin_dir/claude-limits"` leaves all 14 tests green, because `cp` preserves the repo file's +x bit. So the `chmod` is redundant today, and the X_OK assertion cannot catch its removal.
- **Fix:** Optional. Keep the chmod (harmless; guards a checkout that lost the mode), or run one install from a repo copy with the CLI mode set to 0644.

### Issue 3: [severity: LOW]
- **File:** docs/limits-tracking.md (Troubleshooting, "report is empty")
- **Problem:** The text quotes `"mirror ... does not exist"`, which the code prints as `mirror <path> does not exist (no data)`. The `status` example shows `sampler  installed`, while the real line is `installed next to statusline.py`. Both are substring-compatible and not misleading.
- **Fix:** Optional wording touch-up.

### Issue 4: [severity: LOW]
- **File:** tests/test_installer_limits.py:`test_without_limits_the_statusline_writes_no_state`
- **Problem:** This negative control is nearly trivial, since without the sampler file nothing can write state. The useful negative, the repo-copy-inert rule, is covered by the 55-02 sampler tests, not here. This is not a defect.
- **Fix:** None required.

## Mutation results (install.sh backed up with `cp`, restored from the backup, `sha256sum -c` OK, `git status` shows only the expected files)
1. Replace `ext_symlink_add` with `true`: 2 tests fail (`test_installs_all_paths_and_symlink`, `test_second_identical_run_changes_no_content`).
2. Make uninstall `rm -rf` the state dir: `test_uninstall_removes_files_and_symlink_keeps_state` errors.
3. Drop `chmod +x`: all tests still pass (Issue 2).
4. Drop the sampler copy: 4 tests fail or error.
5. (limits_sampler.py) break the realpath rule: the installed-sampler test fails, restored and verified.

## Code Quality Notes
- The uninstall `rmdir ~/.claude/bin` only removes an empty dir, so it is safe if another tool shares `~/.claude/bin`.
- After a bare `--yes` replay, the manifest records the newly offered `limits` as `skipped`. That is the existing installer behaviour for newly offered features, not new, and is documented.
- tasks/28_agent_runtime_telemetry/ untouched. No commit made.

## Questions for User
None.
