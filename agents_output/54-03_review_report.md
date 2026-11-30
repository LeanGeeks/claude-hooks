# Review Report - 54-03 Installer: install the mod, retire the setting

## Verdict: PASS

No BLOCKER or HIGH issues. Two LOW notes.

Verification run:
- `bash -n install.sh` is OK. `shellcheck -S warning` reports 14 findings, the same count as HEAD, so none are new.
- `py_compile tests/test_installer_agent_rows.py` is OK.
- `--module installer_agent_rows`: 12 tests, OK.
- Full suite (`/tmp/54-03-review-suite.log`): Ran 3308, OK, skipped=2. This matches the expected count.
- I ran no `./install.sh` against the real HOME. The only `claude` call I made was the read-only `claude plugin marketplace list --json`, to see the real output shape.

## Completeness Check

| Requirement | Status | Evidence |
|---|---|---|
| Plugin step runs after the settings write, in its own step | met | `_claude_plugin_step` is called right after `build_and_write_settings` in the main flow (install.sh, diff hunk "claude plugins rewrite settings.json themselves"). Nothing runs between the read and the write. Mutation M1 (step moved before the write) fails 4 tests. |
| `del(.subagentStatusLine)` on every install | met | install.sh:2770-2775, inside `build_and_write_settings`, with no feature condition. `test_key_removed_even_when_statusline_is_not_selected` covers it (`--only profiles`). Mutation M2 fails 5 tests. |
| Marketplace: absent adds, other path removes then adds, same path does nothing | met | `_claude_plugin_install`. The tests are `test_fresh_install`, `test_moved_checkout_removes_then_adds` and `test_reinstall_changes_nothing`. A non-directory source also gets remove then add. |
| Plugin: not installed installs, installed does nothing | met | The check is `.id == "agent-rows@claude-hooks" and .scope == "user"`. Tests: `test_marketplace_present_plugin_missing_installs_only_the_plugin` and re-install. Mutation M4 fails the re-install test. |
| Unreadable list output warns and changes nothing | met | Both `list --json` reads are checked with `jq -e 'type=="array"'`. On failure the step warns, sets the status and makes no change. No test feeds the stub garbage output (see LOW-1). |
| `subagent.py` no longer copied and removed from `~/.claude/statusline/` | met | install.sh:196-202 does the `rm -f`. Uninstall still removes it too. `test_migration_removes_old_key_and_script` covers it. |
| `SUBAGENT_STATUSLINE_INSTALLED` and its summary lines gone | met | `grep` finds no remaining references. The summary now has `agent rows (mod agent-rows@claude-hooks): $AGENT_ROWS_STATUS`, with the statuses installed, not installed (claude CLI not found), not installed (a claude plugin call failed), skipped and not selected. |
| Failure handling | met | `_claude_plugin_run` warns and returns 1. `_claude_plugin_step` always returns 0. Nothing touches the settings backup. `test_failed_plugin_call_warns_and_keeps_the_settings` and `test_claude_missing_warns_and_install_succeeds` cover it. |
| Uninstall: plugin uninstall then marketplace remove, after the settings write; key stays in `UNINSTALL_SETTINGS_KEYS` | met | `_claude_plugin_uninstall`, plus install.sh:256. `test_uninstall_removes_plugin_then_marketplace` checks that `statusLine` is already gone from settings at call time, and checks the order. |
| `--yes` manifest replay, no new feature id | met | The step is driven by `FEATURE_ACTIONS[statusline]`. `test_yes_replay_of_the_manifest_covers_the_mod` covers replay. |
| `CLAUDE_BIN` seam | met | `_claude_plugin_bin`. Without `CLAUDE_BIN` and with `NO_EXTERNAL` unset, a normal install resolves `claude` on `PATH` and runs the step, so real users are not affected. |
| Every §7 installer case has a test | met | Fresh, re-install, moved checkout, `claude` missing, migration, uninstall and ordering all have tests. The extras are replay, a failed call, key removal when the feature is not selected, and the `NO_EXTERNAL` guard. |
| install.sh rule from reviewer.md step 6 | met | The diff adds no `crontab`, `systemctl`, `loginctl`, `tmux set` or `ln -s`. |
| `docs/installer.md` | met | It covers what the feature installs, that the mod is read live from the checkout, the removal of the old key and script, uninstall, and a `CLAUDE_BIN` section. |
| Done-when: no `subagentStatusLine` after a sandboxed install, calls in order after the settings write, second install changes nothing | met | `test_fresh_install`, `test_ordering_...` and `test_reinstall_changes_nothing`. |

## Safety: can any test reach the real `claude`?

- **Other installer tests:** every other test that runs install.sh sets `CLAUDE_INSTALL_NO_EXTERNAL=1` and has no `CLAUDE_BIN`. The guard skips the step, so they cannot reach the real binary. `--dry-run` exits before any settings write or plugin step.
- **The new tests:** they always set `CLAUDE_BIN` to the stub, or to a path that does not exist. A tripwire `claude` sits first on `PATH` and every `tearDown` asserts it never ran.
- **Guard and real users:** the guard only fires when `NO_EXTERNAL=1` and `CLAUDE_BIN` is unset, so it does not change behaviour for real users.

## Issues Found

### Issue 1: severity LOW
- **File:** install.sh, `_claude_plugin_install` (the "same path" comparison), and `SCRIPT_DIR` at install.sh:15
- **Problem:** the comparison is a plain string match of `$SCRIPT_DIR` against the marketplace `.path`. `SCRIPT_DIR` is the logical `cd && pwd` path with no trailing slash. If the checkout is reached through a symlink and Claude stores the resolved path (not verifiable without running `marketplace add`), every re-install sees a "moved" checkout. It would then remove and re-add the marketplace, which also drops the plugin, so the plugin is reinstalled each time. That is churn, not corruption. Nothing tests path normalisation.
- **Fix:** compare `realpath` of both sides, or confirm Claude's stored form when 54-05 runs live.

### Issue 2: severity LOW
- **File:** tests/test_installer_agent_rows.py
- **Problem:** the unreadable-list-output case (non-JSON from `marketplace list` or `plugin list`) is implemented but untested. A related gap: the stub's `fail` switch only fails `marketplace add`.
- **Fix:** add one stub mode that prints garbage for `list` and asserts there are no changing calls and a warning.

### Note (not an issue)
- If a developer exports `CLAUDE_BIN` to the real `claude` and then runs the other installer tests, those tests would reach it. This is unlikely and is documented behaviour of the seam.

## Code Quality Notes
- The design is clean. Helpers are small, failures are contained, and the statuses are informative.
- The stub's `list --json` shapes mirror the real `marketplace list --json` shape that I checked. The real output has `name`, `source` and `installLocation`. A directory source's `path` could not be verified, because no local directory marketplace is registered.
- `opportunities.md` records the uninstall-when-absent double warning, which is accurate.

## Mutation Results
All mutations were made to install.sh. Each was restored with `cp` from `/tmp/54-03-mut/install.sh.bak`. `cmp` shows the file identical, and `git status --short` shows the same 7 entries as before.

| Mutation | Result |
|---|---|
| M1: move the plugin step before the settings write | 4 tests fail (caught) |
| M2: drop `del(.subagentStatusLine)` | 5 tests fail (caught) |
| M3: marketplace always `add` (same-path check disabled) | 2 tests fail (caught) |
| M4: plugin always `install` | 1 test fails (caught) |

## Questions for User
None.
