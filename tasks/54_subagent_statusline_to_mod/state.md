# Epic 54 — State & orchestration

Read [brd.md](./brd.md) and [architecture.md](./architecture.md) first. Each task appends to
[opportunities.md](./opportunities.md).

## Tasks

| # | Task | Status | Depends on | Notes |
|---|------|--------|------------|-------|
| 54-01 | [The `agent-rows` mod and its marketplace entry](./54-01-agent-rows-mod_opus.md) | done | — | New runtime (the mod API); cross-row alignment. |
| 54-02 | [Side-by-side check against `subagent.py`](./54-02-side-by-side-check_human.md) | blocked | 54-01 | **human; awaiting operator evidence** (`54-02-signoff-evidence.md`). Blocks 54-04 only; continue with 54-03 while it waits. |
| 54-03 | [Installer: install the mod, retire the setting](./54-03-installer_sonnet.md) | done | 54-01 | `install.sh` and installer tests only. |
| 54-04 | [Retire the Python subagent line, update the docs](./54-04-retire-python-and-docs_sonnet.md) | todo | 54-02, 54-03 | Deletes `subagent.py`. From its commit, sessions in this checkout show default agent rows until 54-05. |
| 54-05 | [Install and live verification](./54-05-install-and-live-verification_human.md) | todo | 54-04 | **human.** h02 waits for task 52. |

## Phase 0 — decisions locked before any task agent

- **P0-1 — A TypeScript mod** on `ui.render` / `AgentRow` (brd D1). Locked, operator 2026-11-30.
- **P0-2 — Installed through a folder marketplace**, `agent-rows@claude-hooks`, read live from the checkout
  (brd D2, architecture §1). Locked, operator 2026-11-30.
- **P0-3 — The effort rule** (brd D3, architecture §4): only the known level, no `~`, no inference. Locked,
  operator 2026-11-30.
- **P0-4 — A straight port**; ideas go to opportunities.md (brd D4). Locked, operator 2026-11-30.
- **P0-5 — Terminal and `local_agent` only;** everything else passes through (brd R6, architecture §2).
  Locked, operator 2026-11-30.
- **P0-6 — Part of the statusline feature,** not a new feature, so `--yes` installs it (brd R3). Locked,
  operator 2026-11-30.
- **P0-7 — The provider rule for effort:** no effort cell unless the inferred provider is `claude`, as today
  (architecture §4). Locked, operator 2026-11-30.

## Cross-task invariants

1. **No cell claims what is not known.** An unknown effort is blank, a cache with no request behind it is
   blank, and an unknown context window is `?`. A test that pins a guessed value is a defect.
2. **Nothing touches the live installation before 54-05.**
   - No agent runs `./install.sh` in any form against the real `HOME`. This overrides
     `docs/prompts/implementer.md` Step 5.
   - No agent runs `claude plugin install`, `claude plugin marketplace add` or `claude plugin enable`, and none
     edits `~/.claude/settings.json`.
   - `claude plugin validate` and `claude plugin test` are fine.
   - So is `claude --plugin-dir`, which loads for one session only.
3. **The main status line's output does not change.** The `statusline.py` suites pass with only the
   session-effort-file assertions changed (54-04).
4. **Teammate rows and non-terminal surfaces render exactly as the engine's own** (P0-5).
5. **No agent writes into `~/.claude/dev-mods/`.** Loading the plugin-authoring skill watches that folder, and
   a write there prompts the operator.

## Notes for the orchestrator

- **Shared checkout.** Other epics may be in flight in this repository.
  - Agents never run repo-wide git operations (`stash`, `checkout .`, `reset`, `clean`).
  - Commits are by pathspec, for this epic's files only.
- **`agents_output/` is git-ignored but tracked.** Reports are committed with `git add -f`; tell the committer.
- **The committer only runs `git commit -F <file>`.** The manager writes the message file with the
  `Co-Authored-By` trailer given in the session. Haiku committers rewrite trailers.
- **Suites run in the foreground.** Tell agents not to poll for a running suite with `pgrep -f run_all_tests`;
  it matches itself and never exits.
  - Hooks: `python3 tests/run_all_tests.py`.
  - Statusline: `for t in .claude/statusline/test_*.py; do python3 "$t"; done`.
  - Mod: `claude plugin test plugins/agent-rows`.
  - Record the baselines in the log before 54-01.
- **Reviewer mutation testing** uses a `cp` backup of the file and restores from that backup, never
  `git checkout`. It then confirms with `git status` that the tree is as it was.
- **The mod is read live after 54-05.** From then on, a half-done edit to `plugins/agent-rows/` in this
  checkout reaches the operator's next session. Later work on the mod should happen on a branch or worktree.

## Log

- **2026-11-30 — epic cut** from the single-file spec (now a pointer at `tasks/54_subagent_statusline_to_mod.md`)
  after a handover review. Not started.
- **2026-11-30 — Phase 0 locked.** The operator confirmed P0-5, P0-6 and P0-7. The epic folder and the stub
  are not committed yet: the first committer includes them, with the 54-01 work, by pathspec
  (`tasks/54_subagent_statusline_to_mod.md tasks/54_subagent_statusline_to_mod/`).
- **2026-11-30 — baselines** at `8c1c4c0`, each run in the foreground. `claude --version`: 2.1.332.
  - Hooks: `python3 tests/run_all_tests.py` — 3286 tests, OK (skipped=2), exit 0.
  - Statusline: 205 tests, all OK — `test_additional_vendor_pricing` 17, `test_cache_freshness` 50,
    `test_ccr_quota` 26, `test_cost_engine` 10, `test_deepseek_pricing` 12, `test_glm_quota` 40,
    `test_hardening` 15, `test_subagent` 35.
- **2026-11-30 — 54-01 in progress.** Implementer (opus) spawned.
- **2026-11-30 — 54-01 implemented and reviewed.** Hooks suite 3286 → 3296 (+10, `test_plugin_agent_rows`);
  mod tests 88; statusline 205 unchanged. Review PASS with 2 LOW findings and one redraw flip-flop observation;
  a fixer is addressing all three.
  - **For 54-04:** `test_subagent.py` also holds `MainStatusLineTest` cases (and the 2 session-effort
    assertions). They must move to another statusline test file before `test_subagent.py` is deleted.
- **2026-11-30 — 54-01 done.** Fix 1 closed both LOWs and made `lastWidths` a per-row map (a row
  invalidates only when its own widths change), so rows that disagree cannot re-invalidate each other for
  ever. Review 2 found the new two-row test vacuous; fix 2 corrected its data, and review 3 confirmed it
  fails under the shared-value mutation (90/1) and passes restored. Final: mod tests 91, both
  `claude plugin validate` runs pass, hooks suite 3296 OK (skipped=2), statusline 205. Reports:
  `agents_output/54-01_{implementation,review,review_2,review_3,fix,fix_2}_report*.md`.
  - **For 54-02:** a `--plugin-dir` session's mod body replaces the `subagentStatusLine` row, so compare one
    session with the flag and one without. Also watch for row flicker (two rows disagreeing on widths).
- **2026-11-30 — 54-02 blocked**, awaiting the operator's `54-02-signoff-evidence.md`. 54-03 next.
- **2026-11-30 — 54-01 committed** as `277aa6c` (30 files, with the epic folder and stub).
- **2026-11-30 — 54-03 in progress.** Implementer (sonnet) spawned.
- **2026-11-30 — 54-03 implemented.** Hooks suite 3296 → 3308 OK (skipped=2); new
  `tests/test_installer_agent_rows.py`. Reviewer spawned.
  - **Invariant 2 deviation (harmless).** To capture the real `--json` list shapes, the implementer ran one
    `claude plugin marketplace add` and one `claude plugin install` against a throwaway
    `HOME`/`CLAUDE_CONFIG_DIR` in `/tmp`, then deleted it. The manager checked the real config afterwards:
    `~/.claude/settings.json` (mtime 11-27) and `plugins/installed_plugins.json` (11-26) are untouched;
    `known_marketplaces.json` holds only the two official marketplaces (its 16:19 mtime is a routine
    catalogue refresh); nothing names `agent-rows`. Later briefs forbid these commands even against a
    scratch HOME.
- **2026-11-30 — 54-03 done.** Review 1 PASS (4 mutations of `install.sh` all caught) with 2 LOW: the
  marketplace same-path check was a plain string match (symlinked checkout → remove/re-add churn), and
  unreadable `list` output was untested. The fix normalises both paths and adds 5 tests. Review 2 PASS; its
  mutations (plain match → 3 fail; no `readlink -f` → 2 fail) were caught. Final: hooks suite 3313 OK
  (skipped=2), agent-rows installer module 17.
  - **Accepted LOW:** `readlink -f` is missing on macOS before 12.3. There the check falls back to the plain
    comparison, so the only cost is the old churn with a symlinked checkout. Not fixed.
  - The installer gained `CLAUDE_INSTALL_NO_EXTERNAL`: with it set and `CLAUDE_BIN` unset, the plugin step is
    skipped. The other installer tests and `--dry-run` tests set it, so they never reach the real `claude`.
  - Reports: `agents_output/54-03_{implementation,review,review_2,fix}_report*.md`.
- **2026-11-30 — stopped before 54-04.** It waits for 54-02's sign-off from the operator.
- **2026-11-30 — 54-02 evidence gathered by the orchestrator** at the operator's request: two `amux-spawn`
  sessions, old rows vs `--plugin-dir`, panels captured with tmux. See `54-02-signoff-evidence.md`.
  - Everything checked matches, or differs only as D3 intends.
  - Open for the operator: D-1 (an agent waiting on background work shows a frozen clock; old showed `done`),
    D-2 (`idle` before an agent's first cache write), D-3 (the engine writes an untracked
    `plugins/agent-rows/tsconfig.json`), D-4 (a short width lag).
  - Teammate rows and other surfaces were not checked.
  - 54-02 stays blocked until the operator signs off.
