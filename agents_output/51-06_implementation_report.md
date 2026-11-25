# Implementation Report - 51-06 on_applied hook (P0-5 = b)

## Summary

The listener runs an optional machine-local argv hook, `[questions_listen] on_applied = [...]`, after a successful apply (outcome applied or late). The command is read only through `load_listen_config`. It is started without a shell, in its own process group, and a daemon thread kills the group after 10 s (`ON_APPLIED_TIMEOUT_S`). Epic 23 invariant 8 is amended in writing in two files.

## Files Modified

- .claude/hooks/questions_listen_lib.py: `ListenConfig.on_applied` and its parsing (a string or malformed list is rejected with a logged warning and added to `errors`; no hook runs). `Listener._run_on_applied` and `_reap_hook`. Called from `process_answer` after `_terminal`, and from `retry_pending` after `_drop_pending`. `redacted()` shows only whether a hook is set.
- tests/test_unit_questions_listen.py: `HookTestCase`, `TestOnAppliedHook` (9 tests), `TestOnAppliedConfig` (4 tests).
- tasks/23_async_questions/state.md: invariant 8 amendment.
- docs/async-questions.md: new section "The on_applied hook" plus the same invariant exception. Wider user-facing docs are left for 51-07.

## Verification

- `python3 -m py_compile` on the lib and the test file: PASS.
- `python3 tests/run_all_tests.py --module unit_questions_listen`: Ran 193, OK.
- Full suite `python3 tests/run_all_tests.py`: Ran 3244, OK (skipped=2).

## Decisions

- The hook fires on any successful apply by the listener machinery: the feed, the retry pass after a `pending` outcome, the reconcile pass, and `--apply-relay` (the last two go through `process_answer`). Tested.
- It does not fire for already, ack, pending, or the cancelled/expired/missing outcomes recorded by reconcile.
- The hook is not waited on inline. The Popen is followed by a daemon reaper thread. The test checks that a hung hook is killed together with its child process and that the loop does not block.
- `TestOnAppliedConfig` subclasses `TestListenConfig` to reuse its helpers, so that class's existing tests run twice. This is harmless.

## Blockers

None.

## Questions for User

None.
