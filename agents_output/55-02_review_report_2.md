# Review report 2 - 55-02 meter sampler (after fixes)

Verdict: PASS. 0 BLOCKER, 0 HIGH, 0 MEDIUM, 0 LOW (2 informational notes).

Build/tests: py_compile OK. Full loop: 205 existing + 42 sampler, all pass. Sampler file alone: 42 OK; unittest discover: OK.

## Fix verification (mutate, run, restore from cp backup, cmp identical, git status unchanged)
- M1 (`c > p` -> `c != p`): killed by test_decreasing_mark_is_not_fresh and test_grew_unit.
- M2 (walk up for .git and return inert): killed by test_installed_under_home_with_git_is_active and test_simulated_install_with_home_git_samples. Inverting the realpath comparison kills 8 tests (both directions covered, incl. CLAUDE_CONFIG_DIR, symlink, repo copy).
- L1 (spawn fallback to real CLI when only STATE_DIR set): killed by test_state_dir_without_cli_never_spawns.
- L3 (previous None treated as 0): killed by test_grew_unit and test_previously_missing_component_is_not_fresh.
- L4 (drop future-stamp check): killed by test_future_stamp_is_stale.
- L2 (remove `with _Lock`): killed by test_gate_read_append_and_write_are_under_the_lock (event-order test; no real race test, acceptable).

## Import-time vs per-call
- At import: CLAUDE_CONFIG_DIR, HOME and __file__ (via _INSTALLED). Per call: CLAUDE_LIMITS_STATE_DIR, CLAUDE_LIMITS_CLI, CLAUDE_LIMITS_MACHINE/CLAUDE_JSON; _account also reads CLAUDE_CONFIG_DIR and HOME per call.
- Tests do not depend on import order: location tests call `_is_installed_copy(file)` directly with patched env (the function takes the path and reads env per call), and the end-to-end location tests run a fresh subprocess with a copied module. The only test touching `_INSTALLED` asserts the repo copy is False, which holds regardless of env. All env changes use mock.patch.dict with cleanup; sampler file passes alone and in the loop with identical counts. No state leaks.
- Info: a real install where CLAUDE_CONFIG_DIR is set to a different value at refresh time than at import cannot happen (one process per refresh).

## L2 lock
- _Lock is a context manager; `return` inside the with (gate suppression) and any exception both go through __exit__, which closes the file (releases flock). fcntl missing -> no-op, no deadlock. If open/flock raises in __enter__, no lock is held (an unclosed fd is reclaimed on GC; process is short-lived). Exceptions propagate to the caller's try and are swallowed.
- _append_sample's `with open` closes (flushes) the complete newline-terminated line before sampler.json is rewritten and before unlock. Lock is only taken in the write branch.
- Info: flock on a pathological FS that blocks indefinitely would stall the status line; same posture as the spec, not actionable.

## Spec 2.1 re-check (steps 1-6)
Unchanged from review 1 apart from the fixes; read against the new code: numeric/NaN/bool checks, key, atomic session write only on change, strict-growth freshness, 300 s gate with equal values, line key order, spawn with stamp touched first, start_new_session, DEVNULL, missing CLI no spawn. All intact.
statusline.py diff is still only the 7-line guarded call site (import in try, observe after write_session_effort_state). Byte-identical output with/without sampler is covered by the existing stdout-equality tests (pass).

## Budget (independent script, 2000/500 iterations)
Common case 0.014 ms/call (suite 0.015; target 2 ms). Write case 0.226 ms/call (suite 0.215; target 5 ms).

## Rules
No install.sh, no real-path writes, no network, no commit, no repo-wide git ops; tasks/28 untouched; scratch only in scratchpad. Source restored byte-identical after mutations.
