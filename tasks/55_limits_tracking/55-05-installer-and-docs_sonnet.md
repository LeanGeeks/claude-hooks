# 55-05 — Installer feature `limits`, and the operator guide

**Status:** todo · **Depends on:** 55-02, 55-03, 55-04 · **Touches:** `install.sh`, installer tests, `docs/`

**Read first:**

- [brd.md](./brd.md): D6, R6.
- [architecture.md](./architecture.md): §5, §2 (paths), §2.5 and §2.6, §6.1 (report options), §7 and §8.
- [state.md](./state.md): the invariants, especially 4.
- **In `install.sh`:**
  - `FEATURES` and `REQUIRED_HOOKS` (`:110-160`), and `MODULE_OWNERS` with its startup assertion (§2);
  - the `claude-history` feature (`:906-980`), the closest model: a CLI plus a symlink into `~/.local/bin`
    through `ext_symlink_add`;
  - the statusline feature (`:180-260`): where `~/.claude/statusline/` is filled;
  - how `--yes` treats a feature id not yet in the manifest;
  - the `ext_*` seam.
- `tests/test_installer_agent_rows.py` and `tests/test_unit_installer.py`: how installer tests sandbox `HOME`
  and run `install.sh`; `CLAUDE_INSTALL_NO_EXTERNAL`.
- `docs/installer.md`: the feature inventory and the "What each feature writes" sections.

## Scope

1. **The `limits` feature** in `install.sh`, per §5:
   - registry entry and order (after `statusline` and `claude-history`, before `questions`);
   - title, writes, default `install`, requires `statusline`, modules `limits_lib.py limits_report.py`;
   - probe, install, uninstall.
   - Add both modules to `REQUIRED_HOOKS` and `MODULE_OWNERS`. The startup assertion must keep passing.
   - Install copies `limits_sampler.py` into `~/.claude/statusline/` and the CLI into `~/.claude/bin/`, then
     symlinks the CLI into `~/.local/bin` under `claude-history`'s PATH rules.
   - The summary line names `claude-limits status`.
   - Uninstall removes those files and the symlink, leaves `~/.local/state/claude-limits/`, and prints that
     it did.
   - The closing import check must import `limits_lib` and `limits_report` when they were copied.
2. **Installer tests** in `tests/test_installer_limits.py`, registered in `run_all_tests.py` as
   `installer_limits`. In a sandboxed `HOME`:
   - **`--only statusline,limits --yes`** installs all four paths, and the symlink resolves.
     - A second identical run changes nothing (compare mtimes or hashes).
   - **`--only limits --yes` without `statusline`** follows the installer's existing rule for an unmet
     `requires`. Pin what that rule does; do not invent a new one.
   - **`--uninstall limits`** removes the files and the symlink and keeps a pre-seeded
     `~/.local/state/claude-limits/marker`.
   - **A manifest replay `--yes`** on a sandbox whose manifest predates `limits` reports it as newly offered
     and does not install it. `--yes --with limits` installs it.
   - **`--list` and `--dry-run`** show the feature.
   - **The installed `statusline.py`** with the installed `limits_sampler.py` beside it, run on a
     claude-subscription payload twice with a growing `cost.total_api_duration_ms`, writes one sample into
     the sandbox's `~/.local/state/claude-limits/samples.jsonl`.
     - Point `CLAUDE_LIMITS_CLI` at a stub so no real sync runs.
     - This is the one test proving that the installed copy is not inert.
3. **`docs/limits-tracking.md`**, the operator guide:
   - what is measured and how (sampler, freshness, scanner), and where the data lands (local state dir →
     relay tables → mirror);
   - the commands, with examples: `sync`, `status`, `report` and its options, `--json` for hyppie-flow, a
     controlled-experiment window with `--from/--to`;
   - **install on another machine**, step by step:
     1. `git pull` in the checkout;
     2. `./install.sh --yes --with limits`;
     3. `claude-limits sync`;
     4. `claude-limits status`.
     It needs the relay config that the `telegram` feature's binding already wrote; without one, data stays
     queued.
   - the privacy allowlist (§8) and what is never sent;
   - **measured vs estimated** (§7), verbatim in substance;
   - troubleshooting: an empty report, "insufficient data", a meter-blind day, a second account, a stale
     outbox.
   - **The WR-15 and WR-17 recipes:**
     - for WR-15, how to run a window where main sessions use 5-minute writes, so that TTL and session type
       come apart (F6);
     - for WR-17, the peak fit and how many weeks it needs before its interval is useful.
     - Describe these; the hyppie-flow loop runs them.
4. **`docs/installer.md`:** add `limits` to the feature table and the "What each feature writes" section.

## Constraints

- **Never run `./install.sh` in any form against the real `HOME`.** Tests use their sandbox. The real install
  is 55-06, run by the orchestrator.
- Do not change other features' behaviour. Every existing installer test stays green.
- The hooks suite stays green; record the count.

## Done when

- `python3 tests/run_all_tests.py` is green, including `installer_limits`.
- `bash -n install.sh` is clean.
- The docs are written; the report lists their sections.
