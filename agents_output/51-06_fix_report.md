# Fix Report - 51-06 on_applied hook

Full suite: `python3 tests/run_all_tests.py` -> Ran 3236, OK (skipped=2). Implementer: 3244.
Delta -8 = -11 (TestOnAppliedConfig no longer re-runs the inherited TestListenConfig tests; unit_questions_listen 193 -> 184 with the 2 new tests counted) +3 new tests (1 CLI hang test, 2 already-guard tests).

## Issue 1 (HIGH) - CLI orphans a hung hook
- `Listener` now records its reaper threads (`_hook_threads`, lock-protected, pruned of finished threads on each add) and exposes the public `Listener.wait_for_hooks(timeout=None) -> bool` (default ON_APPLIED_TIMEOUT_S + 2; joins the reapers, which kill the process group at the bound). `cmd_apply_relay` (shell/claude-questions) calls `listener.wait_for_hooks()` right after `apply_relay`, before printing. Output and exit code are untouched by the hook outcome; the listener loop never calls the wait.
- Also moved `ON_APPLIED_TIMEOUT_S` above the `ENTRY_OUTCOMES` comment block (review code-quality note).
- Test: `TestApplyRelay.test_hung_on_applied_hook_is_bounded_before_the_cli_exits` (tests/test_unit_questions_diagnostics.py): hung hook (with a grandchild) configured in the relay config, bound patched to 0.5 s, drives `main(["--apply-relay", ...])`; asserts rc 0, normal output, bounded elapsed, and the hook's process group dead when main returns.
- Before: cp-restored the original lib + CLI (backups in /tmp/fix51) -> `FAIL: test_hung_on_applied_hook_is_bounded_before_the_cli_exits`. After: passes (diagnostics module 66 OK).

## Issue 2 (MEDIUM) - untested already guards
New tests in `TestOnAppliedHook` (tests/test_unit_questions_listen.py), Q-613 shape (answer cited in the queue file, no outcome recorded):
- `test_already_cited_answer_with_no_outcome_records_it_but_never_fires` (feed / process_answer): outcome recorded as applied, one marker, no hook.
- `test_retry_pass_over_an_already_cited_answer_never_fires` (retry_pending): pending dropped, outcome applied, no hook.
Mutations (cp backup, mutate, run, cp restore):
- M1 `if not already:` -> `if True:` in process_answer: the first new test FAILS (suite 184, failures=1).
- M3 same in retry_pending: the second new test FAILS (failures=1).
- Restored with cp; `diff` against the backup clean; `git status --short` shows only the expected modified files (plus shell/claude-questions and the diagnostics test, which I changed on purpose).

## Issue 3 (LOW) - duplicate config tests
`ListenConfigHelpers` mixin (setUp/tearDown/_write); `TestListenConfig` and `TestOnAppliedConfig` both use it with `unittest.TestCase`. TestListenConfig's tests now run once.

## Issue 4 (LOW) - docs
- docs/async-questions.md: added that the hook inherits the listener's whole environment plus the four QUESTIONS_* variables (trusted command); the 10 s kill claim now says the listener kills in a background thread and `--apply-relay` fires the hook and waits at most about 12 s so the bound holds, with output and exit code independent of the hook.
- tasks/23_async_questions/state.md invariant 8 amendment: same "killed after 10 s" claim qualified for the CLI path.

## Files changed
.claude/hooks/questions_listen_lib.py, shell/claude-questions, tests/test_unit_questions_listen.py, tests/test_unit_questions_diagnostics.py, docs/async-questions.md, tasks/23_async_questions/state.md. Not touched: tasks/51.../state.md, the 51-06 task file. No git write operations.
