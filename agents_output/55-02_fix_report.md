# 55-02 fix report

Files: .claude/statusline/limits_sampler.py, .claude/statusline/test_limits_sampler.py.
Tests: 205 existing unchanged + 42 in test_limits_sampler (was 28; +14) = 247, all pass.

- M1: tests in TestMarkFreshness: test_decreasing_mark_is_not_fresh (api component down, then cost component down), test_grew_unit. Mutation `>` to `!=` in `_grew` now fails both.
- M2: `_is_installed_copy` / `_INSTALLED` replace `_in_git_checkout` / `_REPO_COPY` (limits_sampler.py, top; `_state_dir` follows). Active iff STATE_DIR set or realpath(dirname(file)) == realpath($CLAUDE_CONFIG_DIR|~/.claude + /statusline). Tests (TestLocation): install with .git at HOME is active (unit and real subprocess run of a copied module), other path inert (unit and subprocess), CLAUDE_CONFIG_DIR variant, symlinked dir; the existing repo-copy test now asserts `_INSTALLED` is False.
- L1: `_maybe_spawn` returns when CLAUDE_LIMITS_CLI is unset and CLAUDE_LIMITS_STATE_DIR is set. Test: test_state_dir_without_cli_never_spawns (a real-looking CLI under temp HOME exists, Popen mocked, 0 calls, no stamp).
- L2: `_Lock` context manager; `_record` now holds samples.lock across gate read, append and sampler.json rewrite (`_append_sample` no longer locks itself). The lock is taken only in the write branch, so idle/common calls are unaffected. A deterministic race test is not feasible (needs real process interleaving); TestLockedGate asserts the event order lock, gate-read, append, gate-write, unlock, and all sequential tests are unchanged.
- L3: `_grew` requires both values numeric (non-bool) and cur > prev. Tests: test_grew_unit, test_previously_missing_component_is_not_fresh.
- L4: `_maybe_spawn` treats a stamp with mtime > now + 60 as stale. Tests: test_future_stamp_is_stale (stamp rewritten to now), test_slightly_future_stamp_still_suppresses.

Budget (1000 calls, in-suite): common case 0.015 ms/call (target 2 ms), write case 0.216 ms/call (was 0.20; target 5 ms). Location check is computed once at import, so the hot path is unchanged.
Not done: no commit, install.sh, or real-path writes; tasks/28 untouched.
