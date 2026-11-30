# Review 2 - task 51-06 (on_applied hook)

Verdict: **No issues.** All four first-review findings are fixed.

## HIGH - CLI orphaned a hung hook: fixed
- `shell/claude-questions:982-985`: `cmd_apply_relay` now calls `listener.wait_for_hooks()` right after `apply_relay` and before printing. The result dict and the exit code come only from `result`, so the hook outcome cannot change them.
- `wait_for_hooks` (`questions_listen_lib.py`) is public. It joins the recorded reaper threads against a single shared deadline of `ON_APPLIED_TIMEOUT_S + 2`, so the wait cannot exceed the bound plus a margin. Each reaper kills the process group (`killpg` SIGKILL) at `ON_APPLIED_TIMEOUT_S`. The resident loop never calls it, and the `_run_on_applied` fire path is unchanged and still non-blocking.
- My own repro used a separate driver in `/tmp/rv2` that reuses the `TestApplyRelay` harness (temp workspace, temp index, temp config, fake relay; never the live config). It ran `main(["--apply-relay","9279","--json"])` with the hook `["sleep","37"]`.
  - Bound 1 s: rc 0, normal JSON result `applied`, elapsed 1.01 s. The driver process exited, and `pgrep -x sleep` showed no `sleep 37` afterwards.
  - Bound 0.01 s: rc 0, elapsed 0.02 s, same result, no survivor.
  - The only `sleep` processes left on the machine are not mine (`sleep infinity` and `sleep 3600`, which were already running).
- The new test `test_hung_on_applied_hook_is_bounded_before_the_cli_exits` passes. The fixer says it fails against the original code, and it checks the grandchild's process group too.
- Not a defect: if `apply_relay` raised, `wait_for_hooks` would be skipped. Any hook started in that call would be in the part of the call that did not finish, so nothing is orphaned in practice.

## MEDIUM - already guards: fixed
- Mutating `if not already:` to `if True:` at `questions_listen_lib.py:1479` (`process_answer`) fails exactly `test_already_cited_answer_with_no_outcome_records_it_but_never_fires`.
- The same mutation at `:2007` (`retry_pending`) fails exactly `test_retry_pass_over_an_already_cited_answer_never_fires`.
- Both tests use the Q-613 shape (already cited, no outcome recorded).
- I restored with `cp`, `diff` against the backup was clean, and `git status --short` is unchanged apart from the expected files.

## LOW - duplicate config tests: fixed
- I compared the `TestListenConfig` method names before (HEAD) and after, using AST. The test names are identical (12 test methods in both). The only difference is that `setUp`, `tearDown` and `_write` moved into the `ListenConfigHelpers` mixin (`test_unit_questions_listen.py:1328`).
- `TestListenConfig(ListenConfigHelpers, TestCase)` and `TestOnAppliedConfig(ListenConfigHelpers, TestCase)` no longer inherit test methods from each other. The 11 removed runs were duplicates of those tests, so no coverage was lost.
- The `TestListenConfig` docstring is kept.

## LOW - docs: fixed
- `docs/async-questions.md` now states that the hook inherits the listener's whole environment plus the four `QUESTIONS_*` variables, and that the command is trusted.
- Its text about the kill is accurate for both paths: the resident listener kills in a background thread, and `--apply-relay` waits at most about 12 s, with its output and exit code independent of the hook.
- The invariant-8 amendment in `tasks/23_async_questions/state.md` matches.

## Rest of the diff
- The lib diff also moves `ON_APPLIED_TIMEOUT_S` above the `ENTRY_OUTCOMES` block and adds the thread tracking and `wait_for_hooks`. I found nothing else.
- The only deleted test lines are the `TestListenConfig` class header, which is replaced by the mixin version.

## Tests
- `unit_questions_diagnostics`: 66 OK.
- `unit_questions_listen`: 184 OK.
- I did not run the full suite. The fixer reports 3236 OK, skipped=2.
- No test process of mine is left running.
