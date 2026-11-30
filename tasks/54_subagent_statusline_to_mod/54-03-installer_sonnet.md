# 54-03 — Installer: install the mod, retire the setting

**Status:** todo · **Depends on:** 54-01
**Read first:**
- [brd.md](./brd.md) R1, R3, R4;
- [architecture.md](./architecture.md) §6 and §7 (installer tests);
- state.md invariants;
- in `install.sh`:
  - the statusline feature's install and uninstall functions (around `:180-260`);
  - `build_and_write_settings` (`:2684`);
  - `_apply_uninstall_to_settings` (`:3004`);
  - the summary (`:4620-4635`);
  - how the feature manifest is recorded and replayed by `--yes`;
- the installer tests (`tests/test_installer_*.py`): how they sandbox `HOME` and run `install.sh`;
- `docs/installer.md`.

## Scope

- **Everything in architecture §6:**
  - the `CLAUDE_BIN` seam;
  - the plugin step, run after `build_and_write_settings`;
  - idempotent marketplace add and plugin install, and the moved-checkout case;
  - the unconditional `del(.subagentStatusLine)`;
  - `subagent.py` no longer copied, and removed from `~/.claude/statusline/`;
  - uninstall;
  - summary lines.
- **Installer tests:** the cases listed in architecture §7.
- **`docs/installer.md`:**
  - what the statusline feature installs now;
  - that the mod is read from the checkout;
  - what an install removes (the old key and script);
  - `CLAUDE_BIN`.

## Constraints

- **Never run `./install.sh` in any form against the real `HOME`** (state.md invariant 2). This overrides the
  implementer prompt's Step 5. Tests use their sandbox and the stub.
- Do not touch `plugins/agent-rows/` beyond reading it.

## Done when

- The installer tests cover every case in architecture §7 and pass. `python3 tests/run_all_tests.py` is green;
  record the count.
- After a sandboxed install, the settings file has no `subagentStatusLine`, and the stub's log shows the
  plugin calls in order, after the settings write.
- A second sandboxed install calls nothing that changes state.
