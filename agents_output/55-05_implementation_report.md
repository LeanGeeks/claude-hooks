# Implementation Report - 55-05 Installer feature `limits` and the operator guide

## Summary

Added the `limits` installer feature (registry entry, probe/install/uninstall, two modules in `REQUIRED_HOOKS` and `MODULE_OWNERS`), 14 sandboxed installer tests registered as `installer_limits`, the operator guide `docs/limits-tracking.md`, and the `limits` entries in `docs/installer.md`. Nothing was run against the real HOME.

## Files Created

- tests/test_installer_limits.py - 14 tests (sandboxed HOME, `CLAUDE_BIN` at a nonexistent path)
- docs/limits-tracking.md - operator guide
- agents_output/55-05_implementation_report.md - this report

## Files Modified

- install.sh - `limits` between `claude-history` and `questions` in `FEATURES`; `limits_lib.py`, `limits_report.py` in `REQUIRED_HOOKS` (placed BEFORE `epic_driver_lib.py`, see Decisions) and in `MODULE_OWNERS` (owner `limits` only); `feature_limits_*` functions.
- tests/run_all_tests.py - one entry, `installer_limits`.
- docs/installer.md - "Thirteen features", table row, a "What each feature writes" entry for `limits`, and `~/.local/state/claude-limits/` in the never-removed list.
- tests/test_unit_installer.py - NOT on the allowed list; two minimal edits forced by the new registry entry (see Decisions and Questions).

## Verification

- `bash -n install.sh`: clean. `py_compile` of the new test and `run_all_tests.py`: PASS.
- `python3 tests/run_all_tests.py`: **Ran 3471 tests, OK (skipped=4)**, exit 0, 366 s. Baseline 3457, so +14 (`installer_limits`). The first full run, before the two fixes below, had 3 failures in `test_unit_installer.py` (all caused by the registry change); after the fixes `unit_installer` is 224 OK and the full suite is green. `TestTrapHandlerAgainstRealBash` did not flake.
- Installed (`install.sh` re-run): not applicable, and deliberately not done (state.md invariant 2). Manual checks used a sandbox HOME under the scratchpad (since deleted).

## The pinned rule for an unmet `requires`

The installer **promotes** the prerequisite; it neither refuses nor skips. `--only limits --yes` logs "Promoted prerequisite: statusline (required by limits)", installs `statusline` first, then `limits`, and the manifest records both as `installed`. This is the existing dependency-promotion loop in `install.sh`, unchanged. `test_unmet_requires_promotes_statusline` pins it. The reverse (uninstalling `statusline` while `limits` is in the plan) is refused by the existing `_check_dependency_refusal`.

## Tests (`installer_limits`, 14)

`--only statusline,limits --yes` installs sampler, CLI, both modules, and the symlink resolves (that run uses `CLAUDE_INSTALL_NO_EXTERNAL=0` with a sandbox HOME so `ext_symlink_add` really links; safe because the selection touches no cron/systemd/tmux/profile); second identical run leaves content hashes unchanged; installed files equal the checkout's; no symlink when `~/.local/bin` is missing or off PATH; unmet requires promotes; closing import check passes; probe; uninstall removes files and symlink and keeps `~/.local/state/claude-limits/marker`, and says so; a manifest with the `limits` key removed gets "Newly-offered" under `--yes` and installs nothing, `--yes --with limits` installs it; `--list` order and writes text; `--dry-run` writes nothing; the installed `statusline.py` plus the installed sampler, run twice with growing `total_api_duration_ms` under `HOME=sandbox` (no `CLAUDE_LIMITS_STATE_DIR`, so activation is by realpath), writes exactly one `fresh` sample to the sandbox `~/.local/state/claude-limits/samples.jsonl`, spawns the stub CLI with `sync --quiet`, and produces identical status-line output; a statusline-only install writes no state.

## Guide sections (docs/limits-tracking.md)

What is measured and how; Where the data goes; Commands (`sync`, `status`, `report` with the real option table, examples including `--json` and a `--from/--to` window); Install on another machine; What is sent, and what never is; Measured vs estimated (architecture §7 plus Rev 2: bounds, LAG, inversions, union intervals, gates, Bonferroni); Reading the report; Recipe WR-15 (F6 confound, and why a range covering both regimes is needed; hyppie-flow's procedure not prescribed); Recipe WR-17 (peak fit; says the gate is a floor, plan for several weeks, judge by `ci90`); Troubleshooting (empty report, insufficient data, meter-blind day, second account, stale outbox, `insecure_relay_url`, sampler not installed, command not found, the h02 "no status line in this checkout" finding).

## Exact install commands for other machines (as written in the guide)

1. `git pull` in the claude-hooks checkout.
2. `./install.sh --yes --with limits`
3. `claude-limits sync`
4. `claude-limits status`

(Precondition stated in the guide: the relay config the `telegram` feature wrote must exist, else data stays queued. `--yes` replays the machine's manifest; a bare `--yes` only lists `limits` as newly offered.)

## Decisions

- **`REQUIRED_HOOKS` order.** An existing test (`test_registry_assertion_fires_on_missing_module_owner`) patches install.sh by anchoring on `"epic_driver_lib.py"\n)`, so `epic_driver_lib.py` must stay the last entry. The two `limits` modules go before it.
- **Probe** is `~/.claude/bin/claude-limits` (the symlink is optional, as for `claude-history`).
- **Install** returns 1 if a source file is missing or `_install_modules` fails (a half-installed feature should not be recorded as installed). The sampler copy is not chmod +x (it is imported, not run).
- **Uninstall** also `rmdir`s `~/.claude/bin` if empty (harmless when other features keep files there); module removal is by the existing refcount.
- **WR-15 recipe** says the report must cover both regimes (baseline plus controlled window) in one fit, because a report over an all-5-minute window has no 1 h main-session writes to compare.
- **WR-17 "how many weeks"**: the code pins only the gate (3 days, 24 intervals); the guide says so and does not invent a week count beyond "several weeks, judge by `ci90`".
- During the doc work I ran `claude-limits sync -v` once against a temp state dir and no relay config (the allowed dry-run form); it read `~/.claude/projects` only. Temp dir removed.

## Blockers

None.

## Questions for User

- `tests/test_unit_installer.py` is outside the file list but could not stay unchanged. Adding `limits` before `questions` shifted the selector index (`10a` became `11a` in `test_suboption_blocked_when_feature_is_skip`), and `test_stamps_are_written_after_a_later_feature_changes_a_covered_module` moves `statusline` after `epic-driver`, which now also needs `limits`'s `requires` dropped in that patched copy. Two small hunks (one replacement pair added, one keystroke and its comment). If the orchestrator prefers another approach, only these hunks need reverting.
