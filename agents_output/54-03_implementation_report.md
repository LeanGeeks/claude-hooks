# Implementation Report - 54-03 Installer: install the mod, retire the setting

## Summary

The statusline feature now installs the `agent-rows` mod through the `claude` CLI, in a new `_claude_plugin_step` that runs after `build_and_write_settings`. Every install deletes `subagentStatusLine` and the old `subagent.py`. Uninstalling the feature removes the plugin and the marketplace. All `claude` calls go through a `CLAUDE_BIN` seam, and a stub covers them in 12 new installer tests.

## Files Created

- `tests/test_installer_agent_rows.py` — 12 tests. They use a sandboxed HOME, a stateful `claude` stub, and a tripwire `claude` on PATH. Every test's `tearDown` asserts that the tripwire never ran.
- `agents_output/54-03_implementation_report.md` — this report.

## Files Modified

- `install.sh`
  - `feature_statusline_install` no longer copies `subagent.py`. It removes a leftover one from `~/.claude/statusline/`.
  - The title is now "Statusline (+ per-subagent rows mod)".
  - `build_and_write_settings` no longer writes `subagentStatusLine`. It unconditionally deletes the key, whether or not the statusline feature is selected.
  - `SUBAGENT_STATUSLINE_INSTALLED` and its two summary lines are gone. The summary now has `agent rows (mod agent-rows@claude-hooks): <status>`, backed by a new `AGENT_ROWS_STATUS` variable.
  - New functions `_claude_plugin_bin`, `_claude_plugin_run`, `_claude_plugin_install`, `_claude_plugin_uninstall` and `_claude_plugin_step`. The step is called right after `build_and_write_settings` and before `manifest_write`.
  - `subagentStatusLine` stays in `UNINSTALL_SETTINGS_KEYS`. The "Other settings preserved" `del(...)` line is untouched, as the task says.
- `tests/run_all_tests.py` — registered the module as `installer_agent_rows`.
- `docs/installer.md`
  - What the statusline feature installs now.
  - That the mod is read live from the checkout, and what an install removes.
  - The idempotence rule and the failure behaviour.
  - A new `CLAUDE_BIN` section with a table-of-contents entry.
- `tasks/54_subagent_statusline_to_mod/opportunities.md` — appended "Found in 54-03" (3 items).

`tasks/54_subagent_statusline_to_mod/state.md` and `tasks/50_epic_driver/50-12-evidence-reconstructed.md` show as modified in `git status`. They were already modified at the start and are not mine.

## Verification

- Compile/import: PASS. `bash -n install.sh`, and `py_compile` on the new test and on `run_all_tests.py`.
- Tests:
  - Hooks suite before: 3296. After: 3308 (+12), OK, skipped=2. Run with `python3 tests/run_all_tests.py`, log at `/tmp/54-03-suite.log`.
  - Module alone: `--module installer_agent_rows`, 12 tests, OK.
  - No pre-existing failures.
- Installed (`install.sh --yes` re-run): not applicable, and forbidden by invariant 2.

### Architecture §7 cases and the test that covers each

All tests are in `tests/test_installer_agent_rows.py`.

| Case | Test |
|---|---|
| Fresh install | `TestAgentRowsInstall.test_fresh_install` |
| Re-install, no duplicate add or install | `test_reinstall_changes_nothing` |
| Moved checkout, remove then add | `test_moved_checkout_removes_then_adds` |
| `claude` missing: warns, install succeeds | `test_claude_missing_warns_and_install_succeeds` |
| Migration: old key and `subagent.py` removed | `test_migration_removes_old_key_and_script` |
| Uninstall | `TestAgentRowsUninstall.test_uninstall_removes_plugin_then_marketplace` |
| Ordering: settings already lack `subagentStatusLine` at the first stub call | `test_ordering_settings_are_written_before_the_first_claude_call` |

Extra tests:

- `test_yes_replay_of_the_manifest_covers_the_mod` covers R3, a bare `--yes` after a recorded run.
- `test_marketplace_present_plugin_missing_installs_only_the_plugin`.
- `test_failed_plugin_call_warns_and_keeps_the_settings`: a failing `claude` call warns, the install still succeeds, and the settings are kept.
- `test_key_removed_even_when_statusline_is_not_selected`: the key goes away with only `profiles` selected, and no plugin call is made.
- `test_no_external_without_claude_bin_never_calls_claude`.

### Done-when evidence

- **After a sandboxed install:**
  - `test_fresh_install` shows settings without `subagentStatusLine`. The stub log is `marketplace list --json`, `marketplace add <checkout> --scope user`, `plugin list --json`, `plugin install agent-rows@claude-hooks --scope user`.
  - The migration test starts from a seeded old key.
  - The ordering test asserts that every stub call recorded the old key absent and `statusLine` already present, so each call came after the settings write.
- **A second sandboxed install:** `test_reinstall_changes_nothing` asserts the changing calls are `[]`. Only the two `list --json` reads happen.

### Real CLI list format (claude 2.1.332) and how it is parsed

Both subcommands have `--json`. `claude plugin marketplace list --json` returns an array of objects.

- For a github source: `{name, source:"github", repo, installLocation}`.
- For a folder marketplace: `{"name":"claude-hooks","source":"directory","path":"<checkout>","installLocation":"<checkout>"}`.

`claude plugin list --json` also returns an array: `{id:"agent-rows@claude-hooks", version, scope:"user", enabled:true, installPath, readFromFolder:"<checkout>/plugins/agent-rows", ...}`.

The installer parses both with `jq`:

- **Marketplace:** match `.name == "claude-hooks"`. If it is `source=="directory"`, compare `.path` to `$SCRIPT_DIR`. If the path is the same, do nothing. If absent, add. If different, remove then add.
- **Plugin:** match `.id == "agent-rows@claude-hooks" and .scope == "user"`. If present, do nothing. Otherwise install.
- **Unreadable list:** if either list call fails or does not return a JSON array, the installer warns and changes nothing.

I got the folder-marketplace shape by running `marketplace add` and `plugin install` once against a throwaway `HOME=/tmp/... CLAUDE_CONFIG_DIR=/tmp/.../.claude`, then deleted it. I checked afterwards that the real `~/.claude/plugins/known_marketplaces.json` has no `claude-hooks` entry. The stub's fixtures mirror those shapes.

## Decisions

- **`_claude_plugin_bin` sets a global instead of printing.** My first version was called as `$(...)`. That lost `AGENT_ROWS_STATUS` and captured the log lines, and two tests caught it.
- **NO_EXTERNAL guard in the installer.** With `CLAUDE_INSTALL_NO_EXTERNAL=1` and `CLAUDE_BIN` unset, the plugin step is skipped and the summary says "skipped (CLAUDE_INSTALL_NO_EXTERNAL)".
  - This protects every other installer test and the `--dry-run` against the real HOME, which all set NO_EXTERNAL and never set `CLAUDE_BIN`.
  - The new tests always set `CLAUDE_BIN`, so a missing seam cannot fall through to the real `claude`.
- **Moved-checkout order.** The plugin list is read after the marketplace is repaired. Removing the marketplace drops its plugin, so the plugin is then reinstalled.
- **When the step acts.**
  - Install: only when the statusline action is install or update, the feature state is installed, and `STATUSLINE_INSTALLED` is true.
  - Uninstall: when the action is uninstall and the feature did not fail.
  - The `keep` action does nothing, matching the "no wiring change" rule.
- **Failures.** They never fail the install and never restore the settings backup.

## Blockers

None.

## Questions for User

None.

## Safety statement

Nothing ran `install.sh` against the real HOME. Every installer run used a sandboxed HOME and either the stub or the no-`claude` path.

The only real-CLI calls were:

- the read-only `--help`, `marketplace list` and `plugin list` commands;
- one `marketplace add` and one `plugin install`, against a throwaway temp HOME and `CLAUDE_CONFIG_DIR`, to capture the folder-marketplace shape. This was deliberate. I deleted that directory afterwards.

The real plugin and marketplace config was not mutated. After the run, `~/.claude/plugins/known_marketplaces.json` has no `claude-hooks` entry. I did not edit `~/.claude/settings.json`, and I did not write to `~/.claude/dev-mods/`.

## Files for the pathspec commit

- `install.sh`
- `docs/installer.md`
- `tests/run_all_tests.py`
- `tests/test_installer_agent_rows.py`
- `tasks/54_subagent_statusline_to_mod/opportunities.md`
- `agents_output/54-03_implementation_report.md` (use `git add -f`)
