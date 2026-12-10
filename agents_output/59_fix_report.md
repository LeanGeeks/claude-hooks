# Fix Report — Task 59 (review issues 1–10)

Nine issues fixed, one documented, per the manager's decisions. All work uncommitted;
no git state command was run; `./install.sh` was never executed; nothing was written
under the real `~/.claude`.

## Per issue

### Issue 1 (MEDIUM, `install.sh` probe) — fixed
- `install.sh` `feature_statusline_probe` (~168–183): `|| return 1` added after the
  `statusLine`-wiring jq **and** after the timers PostToolUse jq, so every check in the
  probe can fail it (a bash function returns only the last command's status; `set -e` is
  intentionally off).
- Rewrote the existing `test_statusline_artifact_without_wiring_is_not_installed`
  (tests/test_unit_installer.py, TestProbeMatrix). It previously passed for the wrong
  reason: with no `settings.json` at all it died on the `[[ -f "$GLOBAL_CONFIG" ]]`
  guard, before any wiring check. It now builds `statusline.py` + `timers_hook.py` +
  a `settings.json` that carries the timers PostToolUse wiring but **no** `statusLine`
  key — a failure is attributable to the statusLine wiring check alone. It tests what
  its name says.
- New `TestTimersHookWiring.test_probe_fails_when_the_statusline_setting_is_missing`:
  full `--only statusline` install, `statusLine` popped from settings — probe must fail.

### Issue 2 (MEDIUM, failed `CronList` wipes `crons`) — fixed
- `.claude/hooks/timers_hook.py` `handle_post_tool_use`, CronList branch (~339–345):
  reconcile happens only when `tool_response` is a dict carrying a `jobs` **list**;
  anything else returns before the write (no write at all, so even `updated_at` is
  untouched).
- `test_a_failed_cron_list_does_not_wipe_crons` — `tool_response` is a plain error
  string; mirror file byte-identical after the run.
- `test_a_cron_list_without_jobs_does_not_wipe_crons` — dict response without `jobs`;
  mirror byte-identical.

### Issue 3 (MEDIUM, blocking lock) — fixed in `timers_hook.py` only
- New constants `LOCK_RETRY_SECONDS = 0.025`, `LOCK_WAIT_SECONDS = 2.0`
  (timers_hook.py:67–68); new `LockBusy` exception; `MirrorLock.__enter__` now takes
  `LOCK_EX | LOCK_NB` in a bounded retry (~80 tries, 25 ms apart) and on timeout closes
  the fd and raises `LockBusy` (~196–227). `handle_event` catches `LockBusy`, notes
  `lock busy after 2 s: <event> skipped, no write` via `_debug` (visible only with
  `CLAUDE_HOOK_DEBUG=1`) and returns — exit 0, no stdout, no write (~505–509).
  `keep_awake_hook.py` untouched, as instructed.
- `TestLock.test_a_held_lock_is_skipped_within_the_bound_not_blocked` — holds `.lock`
  from the test process; asserts returncode 0 + empty stdout, the mirror byte-identical,
  elapsed < 8 s (the bound is 2 s + interpreter start-up; a blocking lock fails via the
  30 s subprocess timeout), and the debug note present.

### Issue 4 (LOW, recurring job dropped by `scheduledTaskId`) — test gap fixed
- `.claude/statusline/test_timers.py`
  `RecurringTest.test_a_fired_recurring_job_is_not_dropped_by_its_scheduled_task_id`:
  recurring job `370da734` whose id appears as a `scheduledTaskId` firing record in the
  transcript tail, with `next_fire_at` one hour stale, must still render with the time
  recomputed from its cron (`⏰ 03:07 "Weekly report"`). Proves the `not recurring` guard
  at statusline.py's fired-detection; mutation M6 red.

### Issue 5 (LOW, sweep deleting `.lock`) — test gap fixed
- `TestSweep.test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock` now
  records `.lock`'s `st_ino` **and** `st_mtime_ns` before the run and asserts both
  unchanged after. The old `assertTrue(lock.exists())` passed vacuously because
  `MirrorLock.__enter__` re-creates `.lock` in the same run; a swept-then-recreated
  `.lock` has a new inode/mtime, so the strengthened assert fails. Mutation M5 red.

### Issue 6 (LOW, I2 with inverted adoption order) — documented as decided
- `tasks/59_timers_in_statusline.md` I2 rewritten to say what the review verified:
  "first park wins" (second mirror dropped) is right when adoption happens in park order
  (A-end, B-end, A-start, B-start → A correct, B shows nothing); when two sessions in one
  cwd `/clear` inside the ~250 ms window and adopt in the opposite order (B-start,
  A-start), B adopts A's park and shows A's timers until the next reconcile or firing —
  wrong data, display-only and self-healing, accepted as a known edge. No test pins the
  wrong behaviour (the existing double-clear test pins the park-order case, which is the
  correct one).

### Issue 7 (LOW, empty mirror files) — fixed
- New `_persist_mirror` helper (timers_hook.py:182–193): every mirror writer
  (`handle_post_tool_use`, `handle_session_start` startup/resume, `_adopt_pending_clear`)
  goes through it; an event that leaves no `crons` and no `wakeup` deletes the file
  instead of writing it, and never creates one when none exists.
- `test_an_empty_job_list_with_no_mirror_creates_nothing` — `CronList` → `{"jobs": []}`
  with no mirror: no file created.
- `test_deleting_the_last_cron_removes_the_mirror_file` — the last delete removes the
  file.
- `test_stop_on_a_wakeup_only_mirror_removes_the_file` — `ScheduleWakeup` `stop: true`
  on a wakeup-only mirror removes the file.
- Existing `test_stop_true_clears_the_wakeup` reworked to create a cron first, so it
  still proves "stop clears the wakeup" on a mirror that survives (with the fix, the
  old wakeup-only scenario deletes the file — now covered by its own test above).

### Issue 8 (LOW, the 50 ms target) — documented as decided
- New dated entry **I6** under "Implementation decisions" in
  `tasks/59_timers_in_statusline.md`, recording the three earlier measured passes
  (hook median ≈ 89–126 ms at load ≈ 11, min ≈ 71–76 ms; floors: bare
  `python3 -c pass` ≈ 41–55 ms, `import json,hashlib,fcntl` ≈ 62–76 ms; hook's own work
  ≈ 16–30 ms over the import floor; `keep_awake_hook.py` no-op ≈ 138–194 ms) plus my own
  fix-pass measurement below; states plainly that the "under 50 ms" target in §A is not
  met and cannot be met by a `python3 <script>` hook on this workstation, and that
  re-specing the target is the operator's decision. The operator's sentence in §A is
  untouched.
- My re-measurement (installed form `[ -f <script> ] || exit 0; python3 <script>`,
  representative F2 `CronCreate` payload, isolated state dir via
  `CLAUDE_TIMERS_STATE_DIR`, n=25, load ≈ 16–17): hook min 105.4, **median 130.3**,
  p90 135.6, max 141.4 ms; bare `python3 -c pass` median 59.5 (min 45.1);
  `import json,hashlib,fcntl` median 102.2 (min 79.0) → the hook's own work ≈ 28 ms
  over the import floor. Consistent with the earlier passes; the interpreter alone
  exceeds the target. `keep_awake_hook.py` was not re-timed (a real run would exercise
  `systemd-inhibit`); the 138–194 ms comparison is cited from the earlier passes.

### Issue 9 (LOW, unknown events create dir + take lock) — fixed
- `timers_hook.py` `handle_event` (~482–494) gates **before** anything is created or
  locked: an event not in `HANDLED_EVENTS`, a PostToolUse whose tool is not in
  `HANDLED_TOOLS`, or a payload whose `session_id` is missing/empty returns immediately —
  no state dir, no `.lock`, no sweep. The per-handler `session_id` guards (now
  unreachable through the single entry point) were removed rather than duplicated.
- `TestRobustness.test_untouched_payloads_never_create_the_state_directory` — unknown
  event, unhandled tool (`Bash`), and `CronCreate` without `session_id` on a fresh state
  dir: exit 0, silent, and the state directory does not exist (3 subtests).

### Issue 10 (LOW, one corrupt job blanks the segment) — fixed
- `statusline.py` `format_timers_segment`: the per-job loop body is wrapped in
  `try/except Exception: continue` — a malformed record costs itself, not the segment;
  the `wakeup_fired` computation is guarded the same way (a malformed wakeup record is
  skipped). The outer `try/except Exception: return []` is intact as the last resort.
- `test_a_corrupt_record_is_skipped_and_the_good_timers_render` — recurring job with
  non-numeric `expires_at` **and** `next_fire_at` strings (raises in the loop on the old
  code) plus a good one-shot: the good timer still renders.
- `test_a_malformed_wakeup_does_not_blank_the_good_timers` — `wakeup.fire_at` is a
  non-numeric string **and** a loop-wakeup firing exists in the tail, so the fired-check
  itself raises on the old code; the wakeup is skipped, the good timer renders.

## Mutation proofs

Protocol per mutation: `cp` backup first (kept in /tmp/t59fix/), mutate, run the named
suite, restore with `cp`, verify sha256 identical to the backup, confirm green.

| # | Broken | Suite run | Result |
|---|---|---|---|
| M1 | CronList coerces a missing/error `jobs` to `[]` and reconciles anyway (Issue 2 fix reverted) | unit_timers_hook | RED — `test_a_failed_cron_list_does_not_wipe_crons`, `test_a_cron_list_without_jobs_does_not_wipe_crons` |
| M2 | `flock(LOCK_EX)` blocking again (Issue 3 fix reverted) | unit_timers_hook | RED — `test_a_held_lock_is_skipped_within_the_bound_not_blocked` (subprocess TimeoutExpired: the hook blocked) |
| M3 | `_persist_mirror` always writes (Issue 7 fix disabled) | unit_timers_hook | RED — `test_deleting_the_last_cron_removes_the_mirror_file`, `test_an_empty_job_list_with_no_mirror_creates_nothing`, `test_stop_on_a_wakeup_only_mirror_removes_the_file` |
| M4 | `handle_event` gate removed (Issue 9 fix reverted) | unit_timers_hook | RED — `test_untouched_payloads_never_create_the_state_directory` (all 3 subtests) |
| M5 | sweep filter extended to `.lock` (review's **O_d** redo) | unit_timers_hook | RED — `test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock` (strengthened inode/mtime assert) |
| M6 | `not recurring` guard removed from fired-id drop (review's **O_a** redo) | test_timers.py | RED — `test_a_fired_recurring_job_is_not_dropped_by_its_scheduled_task_id` (the other 39 stayed green — the exact gap the review reported) |
| M7 | per-record `except: continue` → `raise` in both the job loop and the wakeup fired-check (Issue 10 fix disabled) | test_timers.py | RED — `test_a_corrupt_record_is_skipped_and_the_good_timers_render`, `test_a_malformed_wakeup_does_not_blank_the_good_timers` |
| M8 | probe's statusLine jq status discarded again (Issue 1 fix reverted) | test_unit_installer.py TestProbeMatrix + TestTimersHookWiring | RED — `test_statusline_artifact_without_wiring_is_not_installed`, `test_probe_fails_when_the_statusline_setting_is_missing` |

Every restore verified byte-identical (sha256 equal to the backup); post-restore green
runs: unit_timers_hook 43 OK, test_timers.py 40 OK.

One honest catch during M7: the first version of
`test_a_malformed_wakeup_does_not_blank_the_good_timers` was **vacuous** — with no
firing records in the transcript, `any()` never evaluates the `float()` on the corrupt
`fire_at`, so the test stayed green under the mutation. Fixed by adding a firing record
to the fixture transcript; the M7 redo proves it red.

## Verification

All commands foreground with `timeout`, logs under /tmp/t59fix/:

| Command | Result |
|---|---|
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_timers_hook` | **Ran 43 tests — OK** (pre-fix baseline: Ran 36 — OK) |
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_installer` | **Ran 240 tests — OK** (pre-fix baseline: 239 — OK; final post-mutation gate: Ran 240 tests in 390.547 s — OK) |
| `python3 .claude/statusline/test_timers.py` | **Ran 40 tests — OK** (baseline: 37 — OK) |
| `python3 .claude/statusline/test_cost_engine.py` | Ran 10 tests — OK |
| `python3 .claude/statusline/test_deepseek_pricing.py` | Ran 12 tests — OK |
| `python3 .claude/statusline/test_additional_vendor_pricing.py` | Ran 17 tests — OK |
| `python3 .claude/statusline/test_hardening.py` | Ran 15 tests — OK |
| `python3 .claude/statusline/test_glm_quota.py` | Ran 40 tests — OK |
| `python3 .claude/statusline/test_subagent.py` | Ran 35 tests — OK |
| `python3 .claude/statusline/test_cache_freshness.py` | Ran 50 tests — OK |
| `python3 -m py_compile` on timers_hook.py, statusline.py, test_unit_timers_hook.py, test_unit_installer.py, test_timers.py, run_all_tests.py | PASS |
| `bash -n install.sh` | PASS |
| `python3 tests/test_unit_installer.py TestProbeMatrix TestTimersHookWiring` | Ran 14 tests — OK (targeted; used as the M8 baseline/red driver) |

Final post-restore gate (after the last mutation restore, before any further tree write):
unit_timers_hook **Ran 43 tests — OK** (10.6 s), test_timers.py **Ran 40 tests — OK**
(0.7 s), unit_installer **Ran 240 tests in 390.547 s — OK**. No task file was written
after these runs (the only later writes are this report and the manager hand-off).

## Test-count delta

| File | Before | After | Delta |
|---|---|---|---|
| tests/test_unit_timers_hook.py (suite) | 36 | **43** | +7 (2 Issue-2, 1 Issue-3, 3 Issue-7, 1 Issue-9) |
| tests/test_unit_installer.py (suite) | 239 | **240** | +1 (Issue-1 probe test; the rewritten artifact test replaces, not adds) |
| **Suite total** (run_all_tests.py) | 3661 | **3669 expected** | +8, same 2 skips |
| .claude/statusline/test_timers.py (standalone, outside the suite by convention) | 37 | **40** | +3 (1 Issue-4, 2 Issue-10) |

## Disagreements, judgement calls, known residue

- **Wakeup-guard reachability**: `wakeup.fire_at` non-numeric only raises when a
  loop-wakeup firing record exists in the tail (otherwise `any()` over an empty list
  never evaluates the `float()`); the test was built to hit that path for real.
- **Residue, out of the review's scope**: a garbage-but-huge *numeric* `next_fire_at`
  (e.g. 1e20) can still blank the segment at render time if it sorts first — it raises
  in `_format_timer_time` after the loop, where only the outer except stands. The hook
  itself never writes such a value (hand-edited mirrors only), and the outer except
  keeps the rest of the line safe; left as is.
- **Removed, not duplicated**: with the `handle_event` gate in place, the per-handler
  `session_id` guards were dead code and were deleted (single entry point, one
  validation point). An `else: return` for an unknown tool remains inside
  `handle_post_tool_use` as the handler's own contract, though the gate makes it
  unreachable via `main()`.
- Nothing was fixed about `keep_awake_hook.py`'s blocking lock (another task's feature,
  per the brief), and no task-file §A/§Design text was changed beyond the I2 rewrite and
  the new I6.

## Final tree state

`git status --short` (exactly the expected shape, `plugins/agent-rows/tsconfig.json`
untouched):

```
 M .claude/statusline/README.md
 M .claude/statusline/statusline.py
 M docs/installer.md
 M install.sh
 M tests/run_all_tests.py
 M tests/test_unit_installer.py
?? .claude/hooks/timers_hook.py
?? .claude/statusline/test_timers.py
?? plugins/agent-rows/tsconfig.json
?? tasks/59_timers_in_statusline.md
?? tests/test_unit_timers_hook.py
```

sha256sum of the ten files, taken after the very last write and final test run:

```
dae50b529d457602229507a1f57f068cf72a3627c0693f1f9bba32b687f25fef  .claude/hooks/timers_hook.py
b4c5ee94f4d6bc3377c8d734f977a28bd37554985d0584c6930da856d37dbe8f  tests/test_unit_timers_hook.py
3e2b5cafcb00f553ba6d4ace9c04d696e0ee61680932111aca7e899eea30ad41  .claude/statusline/test_timers.py
40dd18c2f7d47839689438afe2c24e9c1c1c0c83740d91250a46edd8feeac9f1  tasks/59_timers_in_statusline.md
1178471744e9dc68af7a89cbfeae36d60405dbfdbd42bc469a7ac074cabe0b5c  .claude/statusline/README.md
bea239380f8a4c5d06bd5d581bd21b00c78e748720cd57b458d73686b91e232c  .claude/statusline/statusline.py
6ab73137ce7bd6b4b6e8d20d10fb8c772ebca7f4db5a998122f2fa62f328da08  docs/installer.md
c2b83766bd83c50a4889783de02fcf37807a6e502f62f3da87ffe2736d52e805  install.sh
5da3974e70fcf666606ebe9cccae3109fded084bad5b539c3c8f5e5ea131f4c8  tests/run_all_tests.py
58fa6827af678222e1775969e6c11d15a17f63be086f925a6db6974948d98f8d  tests/test_unit_installer.py
```

(also verified: every mutation restore was byte-identical to its pre-mutation backup).

`ls ~/.claude/timers ~/.claude/timers_hook_debug.log` → both missing (confirmed before
and after the final runs; `./install.sh` was never run; `CLAUDE_INSTALL_NO_EXTERNAL=1`
and per-test isolated state dirs were used throughout).
