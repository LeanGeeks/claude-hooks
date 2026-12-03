# Implementation Report - 55-02 Meter sampler in the status line

## Summary
Added `limits_sampler.observe()` implementing architecture 2.1 steps 1-6 (stdlib only, never raises, silent, inert off claude-subscription and inert in a git checkout without `CLAUDE_LIMITS_STATE_DIR`), a 7-line guarded call site in `statusline.py` `main()`, and 28 new tests.

## Files Created
- .claude/statusline/limits_sampler.py - the sampler
- .claude/statusline/test_limits_sampler.py - 28 plain-unittest tests

## Files Modified
- .claude/statusline/statusline.py - call site only, after `write_session_effort_state`, before `maybe_write_diagnostic`/print; guarded by `env.provider == "claude" and env.billing == "subscription"`; import in try/except.
  `git diff --stat`: `.claude/statusline/statusline.py | 7 +++++++` (7 insertions, 0 deletions)

## Verification
- Compile/import: PASS (py_compile on all three files; module imports in tests).
- Tests (`for t in .claude/statusline/test_*.py; do python3 "$t"; done`, foreground), all OK:
  additional_vendor_pricing 17, cache_freshness 50, ccr_quota 26, cost_engine 10, deepseek_pricing 12, glm_quota 40, hardening 15, limits_sampler 28 (new), subagent 35. Existing eight files: 205, unchanged. Total 233.
- Budget, measured over 1000 calls (assert bound 10 ms; spec targets 2 / 5 ms):
  - common case (no write, no spawn): 0.015 ms/call
  - write case (session file + sample + sampler.json): 0.199 ms/call
- Installed (install.sh re-run): not applicable (never run). `~/.local/state/claude-limits` does not exist after the tests.

## Decisions
- Step 6 (spawn check) runs on every call that has a valid payload and session key, including baseline and idle refreshes, per 2.1; steps 2-5 and 6 are in separate try blocks so a state-write failure does not stop the sync check.
- The stamp is touched before Popen; if the stamp cannot be created, no spawn happens (avoids spawning on every refresh).
- `_REPO_COPY` (git ancestor of `__file__`) is computed once at import; `CLAUDE_LIMITS_STATE_DIR` is checked per call.
- `fresh` counts a mark component as grown if it is numeric and greater than the previous, or numeric when the previous was null.
- A block's `resets_at` is kept only when its pct is numeric. `cc_version` is null if `version` is not a string. Lines are compact JSON in 4.1 key order.
- Tests always set `CLAUDE_LIMITS_CLI` to a nonexistent path (or a stub in tmp) so no real CLI is spawned; subprocess tests use a temp HOME.

## Blockers
None

## Questions for User
None
