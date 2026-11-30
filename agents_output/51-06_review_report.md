# Review Report - 51-06 on_applied hook (P0-5 = b)

## Verdict: FAIL

One HIGH (the hook is not time-bounded in the `claude-questions --apply-relay` CLI; reproduced). Two MEDIUM test gaps (mutations survive), two LOW.

py_compile on the lib and test file: OK. `python3 tests/run_all_tests.py --module unit_questions_listen`: Ran 193, OK.

## Completeness Check

- argv only from the machine-local config: MET. `load_listen_config` (questions_listen_lib.py ~950-966) is the only place `ListenConfig.on_applied` is set. `grep on_applied` finds no hit in roles_config.py, install.sh, shell/ or the relay. `_run_on_applied` reads only `self.config.on_applied`. `test_roles_toml_on_applied_runs_nothing` puts the key in both `[questions]` and `[questions_listen]` of roles.toml and asserts nothing fires.
- Strings and malformed lists rejected: MET. The parser requires a non-empty list of non-empty str, else it appends to `errors`, logs a warning and leaves the hook empty. `TestOnAppliedConfig` covers a string, `[]`, `["a", 3]`, `[""]` and `5`.
- No shell, data only via env: MET. `Popen(list(argv), shell=False, ...)`. The four QUESTIONS_* variables are set only in the env dict. The test passes a literal `$(touch pwn)` argv element and asserts it arrives verbatim and that no `pwn` file is created.
- After the terminal write, outside every lock: MET. In `process_answer` the call comes after `_terminal(...)` and the `error is not None` return. In `retry_pending` it comes after `_drop_pending`. Neither is inside `mutate_index`, a store lock or a git lock. Only the listener singleton lock is held, and that is not one of the three named.
- Failure swallowed: MET. A Popen exception and a thread-start exception are each caught and logged. `_reap_hook` catches everything. Tests cover a missing binary and a failing exit code.
- Fires once per applied/late: PARTIAL. The code is correct, but two guards are untested (Issue 2).
  - feed: `if not already`.
  - retry: `if not already`.
  - reconcile and `--apply-relay`: both reach `process_answer`, so the same guard applies.
  - A feed/CLI race is safe. `already` comes from the store under the queue lock, so only the writer fires.
  - Recorded outcome, ack, pending, and cancelled/expired/missing return before the call.
  - `--force` on a recorded entry hits the store's `already`, so no fire. If the answer is not in the file, `--force` applies and fires. That is correct, because it really is an apply.
- Time bound: NOT MET in the CLI (Issue 1). It is MET in the long-lived listener.
  - The group kill works (mutation M2 fails the hung-hook test).
  - `start_new_session` is covered (M4 fails the same test).
  - The reaper waits after the kill, so no zombie.
  - stdin, stdout and stderr are all DEVNULL.
- Invariant 8 amendment: MET. It appears in tasks/23_async_questions/state.md (invariant 8) and in docs/async-questions.md (new section). Both are narrow and accurate: argv only, local config only, never roles.toml or a synced file, own process group, 10 s bound, status only logged.
  - One small inaccuracy: the docs say it "never delays or fails ... the loop", which is true. The "killed after 10 s" claim is false for the CLI path until Issue 1 is fixed.

## Issues Found

### Issue 1: [severity: HIGH]

- **File:** .claude/hooks/questions_listen_lib.py `_run_on_applied` / `_reap_hook` (about 1481-1545); caller shell/claude-questions:981 (`cmd_apply_relay`) and :1287 (`sys.exit(main())`).
- **Problem:** the bound lives in a daemon thread. The `claude-questions --apply-relay` CLI applies, prints and exits. The process exit kills the reaper thread. The hook was started with `start_new_session=True` and DEVNULL stdio, so it is orphaned and runs with no bound. That breaks the spec ("detached and time-bounded") and the documented "killed after 10 s".
  - Reproduced with the repo's own code. A `sleep 37` hook was started through `Popen(start_new_session=True)`, then `_reap_hook` ran in a daemon thread with `ON_APPLIED_TIMEOUT_S=1`, and the script exited. Three seconds later `sleep 37` was still alive.
  - The same happens when the listener is stopped or restarted (systemd) while a hook is mid-run. A restart is a lesser case, since the listener would also leave a bound-less orphan.
- **Fix (recommendation):** keep firing hooks from the CLI. Operators run `--apply-relay` exactly to wake the loop after a hand recovery, so suppressing the hook there would defeat R7. Make the owner wait.
  - Have `Listener` track outstanding hook threads (a list of `(thread, proc)`).
  - Add `Listener.wait_hooks(timeout=ON_APPLIED_TIMEOUT_S + 2)`, which joins them.
  - Call `wait_hooks()` in `cmd_apply_relay` after `apply_relay`, before printing or returning.
  - The listener's main loop is unaffected, because it never calls the wait.
  - Add a test that drives `main(["--apply-relay", ...])` with a hung hook and `ON_APPLIED_TIMEOUT_S` patched small. It should assert that the process group is dead when `main` returns.
  - Optional for the shutdown case: on shutdown, kill the groups of still-tracked procs.

### Issue 2: [severity: MEDIUM]

- **File:** tests/test_unit_questions_listen.py `test_not_for_already_ack_or_pending` (about 3100); questions_listen_lib.py ~1476 and ~1980.
- **Problem:** the "already" guards are untested on the paths that matter. Mutations survived with the suite green.
  - M1: replacing `if not already:` with `if True:` in `process_answer` left the suite OK.
  - M3: the same change in `retry_pending` also left it OK.
  - The "already" test case seeds an entry whose `outcome` is already set, so it returns at step 1b and never reaches the store's `already`.
  - The real scenario is the hand-recovered Q-613: no outcome recorded, but the queue file already cites the message. No test covers it.
- **Fix:** add two tests.
  - (a) An entry with `outcome=None` whose queue file already carries `<!-- answer:N -->`, run through the feed. Assert the outcome is recorded and no hook fires.
  - (b) A pending entry whose answer is already in the file, run through `retry_pending`. Assert no hook fires.
  - Optionally add `--apply-relay --force` on an already-cited answer.

### Issue 3: [severity: LOW]

- **File:** tests/test_unit_questions_listen.py:3239 (`TestOnAppliedConfig(TestListenConfig)`).
- **Problem:** subclassing re-runs all of `TestListenConfig`'s tests, about 40 extra executions. Harmless but wasteful, and an inherited test that fails would show up twice.
- **Fix:** move `_write` and the helpers into a mixin, or inherit from `unittest.TestCase` with the helper copied.

### Issue 4: [severity: LOW]

- **File:** questions_listen_lib.py `_run_on_applied` (env construction, ~1500).
- **Problem:** the hook inherits the listener's full environment, including any secret-bearing variables the unit sets. This is acceptable for an operator-chosen local command and the spec says "added to the inherited one", but it is not stated as a security property. The group kill also does not reach a grandchild that calls `setsid` itself.
- **Fix:** none required. Optionally add one sentence to the docs. The test-gap detail above matters more.

## Code Quality Notes

- `ON_APPLIED_TIMEOUT_S` was inserted between the `ENTRY_OUTCOMES` comment block and its constant, so it splits the `#:` comment from `ENTRY_OUTCOMES`. Cosmetic, but the comment now reads as belonging to the timeout. Move it above.
- The hung-hook test is solid. It checks the child's `/proc` state, so zombies are caught, and it asserts the loop stays fast.
- The four mutations ran with a cp backup. The file was restored with cp, `diff` against the backup is clean, and `git status --short` matches the starting state.

## Questions for User

None.
