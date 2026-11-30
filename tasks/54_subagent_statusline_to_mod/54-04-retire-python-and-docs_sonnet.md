# 54-04 — Retire the Python subagent line, update the docs

**Status:** todo · **Depends on:** 54-02 (human sign-off), 54-03
**Read first:**
- [brd.md](./brd.md) D3;
- [architecture.md](./architecture.md) §4 (why the effort writer goes);
- `54-02-signoff-evidence.md`;
- `.claude/statusline/README.md` whole;
- in `.claude/statusline/statusline.py`: `write_session_effort_state`, `_session_state_path` and their call
  site;
- `.claude/statusline/test_hardening.py`.

## Scope

- **Delete** `.claude/statusline/subagent.py` and `.claude/statusline/test_subagent.py`. Any case 54-01 did not
  port must be listed as dropped in the 54-01 report. Check that, and port anything missed.
- **Remove `write_session_effort_state` and `_session_state_path`** from `statusline.py`, and the call at
  `:1529`.
  - First `grep -rn "session-.*\.json\|claude-statusline\|write_session_effort_state" --include=*.py .`
    (excluding `temp/`) to confirm nothing else reads the file. Report what the grep found.
  - Update the tests that assert on it (`test_hardening.py`'s state-file checks, or wherever the grep points).
  - The main line's output must not change: invariant 3.
- **Remove the `subagentStatusLine` block** from the project `.claude/settings.json` (`:311`).
- **`.claude/statusline/README.md`:**
  - Quick setup: drop the `subagentStatusLine` block and the "keep them side by side" sentence. Point to
    `plugins/agent-rows/README.md`.
  - "Per-subagent status line": shorten it to a pointer to the mod's README.
  - Delete "Effort resolution" and "Fields not available"; their content lives in the mod's README now.
  - The sample-output rows with `~` effort.
  - "Prompt cache freshness": the subagent half now comes from `lastRequest`. The main-line half is unchanged.
  - The "Tests" list and the changelog line (`:536`, `:539`).
- **Check the repo for stragglers.** `grep -rn "subagentStatusLine\|subagent\.py\|test_subagent"` outside
  `tasks/`, `agents_output/` and `temp/` should find only:
  - the installer's migration and uninstall code;
  - its tests;
  - docs that describe the removal.

## Done when

- `python3 tests/run_all_tests.py` is green, and the statusline suites
  (`python3 .claude/statusline/test_*.py`) pass. Record both counts.
- The main line's rendered output is the same for the fixtures in `test_cache_freshness.py` and
  `test_hardening.py`. The only assertions changed are those about the removed session file.
- The straggler grep's output is in the report.
