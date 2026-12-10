# Review Report 2 - Task 59: re-review after the fix pass

Re-review of the task-59 fix pass against my first review
(`agents_output/59_review_report.md`). Everything below was re-derived from the code and
live probes, not taken from `agents_output/59_fix_report.md`. The tree state matched
`/tmp/task59_sha_before_review2.txt` before I started and matches it again now (gate
output at the end).

## Verdict: PASS

All ten first-round issues are fixed or decided as the manager directed. No BLOCKER, no
HIGH, no new MEDIUM. 1 LOW still open (documented and accepted by the fixer).

## Per-issue verification

**Issue 1 (MEDIUM, probe's statusLine check dead) — fixed.**
`install.sh:168-183`: `|| return 1` now follows the artifact checks, the `statusLine`
jq **and** the timers PostToolUse jq, so every check can fail the probe. The rewritten
`test_statusline_artifact_without_wiring_is_not_installed`
(tests/test_unit_installer.py:403 TestProbeMatrix) now builds statusline.py +
timers_hook.py + timers PostToolUse wiring with **no** `statusLine` key — a failure is
attributable to the statusLine check alone (it previously passed for the wrong reason,
dying on the missing-`GLOBAL_CONFIG` guard). New
`TestTimersHookWiring.test_probe_fails_when_the_statusline_setting_is_missing`
(tests/test_unit_installer.py:1820) pops `statusLine` after a real install. Mutation N5
below proves both red.

**Issue 2 (MEDIUM, failed CronList wipes crons) — fixed.**
`timers_hook.py:339-345`: reconcile runs only when `tool_response` yields a `jobs`
**list**; anything else returns before any write (not even `updated_at` is bumped).
Live probe: a failed CronList leaves the mirror **byte-identical**. Two new tests pin
both shapes (error-string response and dict-without-jobs). Mutation N4-redo red.

**Issue 3 (MEDIUM, blocking lock) — fixed in `timers_hook.py` only, as directed.**
`timers_hook.py:67-68` (`LOCK_RETRY_SECONDS = 0.025`, `LOCK_WAIT_SECONDS = 2.0`),
`LockBusy` at 196-198, `MirrorLock.__enter__` at 209-223: `LOCK_EX | LOCK_NB` in a
bounded retry; on timeout it closes the fd **before** raising, and `__exit__` (225-227)
always closes it — no fd leak on any path. `handle_event` catches `LockBusy` at
505-509: exit 0, no stdout, no write, debug note only with `CLAUDE_HOOK_DEBUG=1`.
`keep_awake_hook.py` untouched (verified: not in this fix's changes). Live probe: held
lock → rc 0, empty stdout, mirror byte-identical, gave up at **2.1 s**; a normal write
still happens after release. Mutation N1 (blocking again) red via subprocess timeout.

**Issue 4 (LOW test gap, recurring vs `scheduledTaskId`) — fixed.**
`test_a_fired_recurring_job_is_not_dropped_by_its_scheduled_task_id`
(`.claude/statusline/test_timers.py:258`): recurring job with its id in a firing record
and a stale `next_fire_at` must recompute (`⏰ 03:07 "Weekly report"`). Mutation O_a
redo: **RED** (was GREEN in round 1 — the exact gap).

**Issue 5 (LOW test gap, sweep deleting `.lock`) — fixed.**
`test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock`
(tests/test_unit_timers_hook.py, TestSweep) now asserts `.lock`'s `st_ino` **and**
`st_mtime_ns` unchanged across the run — the old `exists()` assert was satisfied
vacuously by `MirrorLock` re-creating the file. Mutation O_d redo: **RED** (was GREEN).

**Issue 6 (LOW, I2 inverted adoption) — documented as decided, per the manager.**
`tasks/59_timers_in_statusline.md:236-242`: I2 rewritten to say exactly what I measured
in round 1 — park-order adoption holds the claim; inverted order shows B A's timers,
display-only, self-healing, ~250 ms window, accepted. The double-clear test pins the
park-order (correct) case; nothing pins the wrong behaviour.

**Issue 7 (LOW, empty mirror files) — fixed.**
New `_persist_mirror` (timers_hook.py:182-193): every mirror writer goes through it —
`handle_post_tool_use` (371), startup/resume (386), `_adopt_pending_clear` (408). An
event that leaves no crons and no wakeup **deletes** the file and never creates one.
Three new tests (delete-last-cron, CronList-[]-with-no-mirror, stop-on-wakeup-only);
`test_stop_true_clears_the_wakeup` reworked to keep a cron so it still tests the
surviving case. Live probes confirm both directions. Mutation N2 red (all 3 tests).

**Issue 8 (LOW, 50 ms target) — documented as decided, per the manager.**
New dated **I6** (tasks/59_timers_in_statusline.md:249-257) records all measured passes
(medians 89–126 ms, 130.3 ms; floors 41–59 ms bare, 62–102 ms with imports; hook's own
work ≈ 16–30 ms over the floor) and states plainly that §A's "under 50 ms" cannot be
met by a `python3 <script>` hook on this workstation; the operator's sentence is left
untouched. My independent re-measurement on the fixed code (n=25, quieter machine):
hook min 67.4, **median 72.2 ms**, p90 80.3; bare `python3 -c pass` median 35.2;
`import json,hashlib,fcntl` median 68.1 — consistent with I6, still above the target.

**Issue 9 (LOW, unknown events create dir + take lock) — fixed.**
`handle_event` (timers_hook.py:482-494) gates before anything is created: event not in
`HANDLED_EVENTS`, PostToolUse tool not in `HANDLED_TOOLS`, or missing/empty
`session_id` → return with no state dir, no `.lock`, no sweep. New test
`test_untouched_payloads_never_create_the_state_directory` covers all three on a fresh
dir. Mutation N3 red. Legitimate events still pass: the sweep runs for every
`SessionStart` (the gate only needs event+session_id, which real payloads carry — F2),
and `SessionEnd` with `reason: "clear"` parks (live probe 6: park → adopt round trip
intact). The per-handler `session_id` guards were removed, not duplicated — fine, the
gate is now the single validation point on the only entry path (`main` →
`handle_event`).

**Issue 10 (LOW, one corrupt job blanks the segment) — fixed.**
`statusline.py` `format_timers_segment`: the job-loop body is wrapped in
`try/except Exception: continue` and the `wakeup_fired` computation likewise (→
`wakeup = None`). Verified by reading the statement order: every `float()` conversion
that can raise happens **before** any `entries.append`, so a skipped record cannot
change what the good records render. The outer `try/except Exception: return []` is
intact as the last resort. Two new tests; mutations N6 + N6b red (one each).

## Regressions in the touched code

- **`_persist_mirror` paths** (checked against the events table): CronCreate writes;
  CronDelete/ScheduleWakeup-stop/startup-filter delete the file when nothing remains;
  a successful `CronList {"jobs": []}` with a live wakeup keeps the file (wakeup-only);
  adopt writes the park under the new key and consumes the park file in both the write
  and the nothing-left case; a failed adopt leaves the park for a retry. The park
  itself is written directly (tmp + `os.replace`), correctly not via
  `_persist_mirror`. No path can leave a half-written file (atomic replace; failed
  tmp writes are unlinked) and no stale file survives a successful sequence — all
  verified live (probes 1, 2, 4, 5, 6).
- **`handle_event` gate**: cannot skip a legitimate event — all three wired events are
  in `HANDLED_EVENTS`, all four tools in `HANDLED_TOOLS`; sweep runs after the gate on
  every `SessionStart`; the `SessionEnd clear` park passes the gate. A malformed
  SessionStart (no session_id) now skips the sweep too — intended gate behaviour; no
  real payload looks like that (F2).
- **Bounded lock**: normal write unaffected (probe 4); timed-out hook exits 0 silent
  with no partial file (probe 3, and the test); fd closed on every exit path
  (success, LockBusy, handler exception via `with`).
- **Per-record except**: outer `try/except Exception: return []` intact; skipped
  records cannot alter the rendering of good ones (raise points all precede appends).
- **Probe**: each of the five checks can fail it (`|| return 1` everywhere); a correct
  install passes (`test_probe_passes_after_install` green in the suite run).

## Issues Found

### Issue 11: [severity: LOW] (still open, documented, accepted) — a huge-but-numeric field can still blank the segment at render time

- **File:** `.claude/statusline/statusline.py` — `_format_timer_time` call sites at
  render (after the per-record loop)
- **Problem:** The Issue-10 fix covers the record loop and the wakeup fired-check, but
  a hand-edited mirror with a garbage *numeric* value (e.g. `next_fire_at: 1e20`) that
  sorts first raises in `datetime.fromtimestamp` at render — outside the per-record
  guard — and the outer `except` blanks the whole segment. The hook never writes such a
  value; the line itself stays safe. The fix report discloses this residue.
- **Fix (if ever wanted):** clamp/validate numeric fields when building `entries`, or
  wrap the final render in the same per-record guard. Acceptable to leave.

No other new or still-open issues. Two observations, not issues: (a) a `LockBusy`
during `SessionEnd` skips the delete, leaving the dead session's mirror for the 30-day
sweep — inherent to the accepted fail-open semantics, unread by anyone (different
session key); (b) the dict-coercion at `handle_post_tool_use` (`tool_response` non-dict
→ `{}`) gives defence in depth: my first N4 attempt (guard-only mutation) stayed green
because the resulting `TypeError` also produced "no write" — the faithful old-style
mutation reconciles-away instead (N4-redo, red). The behaviour-pinning tests are
stronger than the mutation first suggested.

## Mutation proofs

Protocol: `cp <file> /tmp/task59_review2_<n>.bak` → mutate → run the named suite →
`cp` back → sha256 restore check (all restores byte-identical; final gate passes).
O_a and O_d are my round-1 mutations that were green then and must be red now; N1–N6
are new, on the fixed code.

| # | Mutation | Suite | Result |
|---|---|---|---|
| O_a | `not recurring` guard removed from the fired-id drop | test_timers.py | **RED** — `test_a_fired_recurring_job_is_not_dropped_by_its_scheduled_task_id` |
| O_d | sweep filter extended to `.lock` | unit_timers_hook | **RED** — `test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock` |
| N1 | lock made blocking again (`LOCK_NB` dropped) | unit_timers_hook | RED — `test_a_held_lock_is_skipped_within_the_bound_not_blocked` (subprocess timeout: the hook blocked) |
| N2 | `_persist_mirror` always writes (`if False:`) | unit_timers_hook | RED — the 3 Issue-7 tests |
| N3 | `handle_event` gate disabled (unknown-event check) | unit_timers_hook | RED — `test_untouched_payloads_never_create_the_state_directory` |
| N4 | CronList reconciles anything, guard-only removal | unit_timers_hook | GREEN — behaviourally equivalent, see observation (b) |
| N4r | faithful redo: missing/error `jobs` coerced to `[]` and reconciled (old code) | unit_timers_hook | RED — both Issue-2 tests |
| N5 | probe's statusLine jq `|| return 1` removed | TestTimersHookWiring + TestProbeMatrix | RED — `test_probe_fails_when_the_statusline_setting_is_missing`, `test_statusline_artifact_without_wiring_is_not_installed` |
| N6 | job-loop `except: continue` → `raise` | test_timers.py | RED — `test_a_corrupt_record_is_skipped_and_the_good_timers_render` |
| N6b | wakeup fired-check `except` → `raise` | test_timers.py | RED — `test_a_malformed_wakeup_does_not_blank_the_good_timers` |

## Suite results

All runs after the last tree write (the final mutation restore; restore verified against
the snapshot before running). Logs in `/tmp/t59rev/r2_*`.

| Command | Result |
|---|---|
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_timers_hook` | **Ran 43 tests — OK** (8.975 s) |
| `… --module unit_installer` | **Ran 240 tests — OK** (311.4 s) |
| `python3 .claude/statusline/test_timers.py -v` | **Ran 40 tests — OK** (0.557 s) |
| `python3 -m py_compile` on timers_hook.py, statusline.py, test_unit_timers_hook.py, test_timers.py, test_unit_installer.py, run_all_tests.py | PASS |
| `bash -n install.sh` | PASS |

Test counts: `tests/test_unit_timers_hook.py` has 43 test methods, `TestTimersHookWiring`
has 9 → suite gains **52** over the manager's 3617 baseline → **3669 expected** with the
same 2 skips (full suite is the manager's gate, not run here). `.claude/statusline/test_timers.py`
holds **40** and stays outside `run_all_tests.py` by convention. `unit_installer` went
239 → 240 (+1), matching the fix report.

### Final gate (after the last tree write)

`sha256sum -c /tmp/task59_sha_before_review2.txt` → **all ten files: OK** (exit 0).

`git status --short` — exactly the expected shape:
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
`ls ~/.claude/timers ~/.claude/timers_hook_debug.log` → **both missing**.
`./install.sh` never run; no git state command that writes was used;
`plugins/agent-rows/tsconfig.json` untouched.

## Timing

Installed form, representative F2 `CronCreate` payload, isolated state dir, n=25
(measured after the suite runs, quiet machine): hook min 67.4 ms, **median 72.2 ms**,
p90 80.3 ms, max 85.8 ms; bare `python3 -c pass` median 35.2 ms;
`import json,hashlib,fcntl` median 68.1 ms. Consistent with I6's recorded passes; the
interpreter alone exceeds the 50 ms target, and the lock retry adds nothing to the
uncontended path (single `LOCK_NB` try succeeds). Lock-busy cost is bounded at ~2 s,
exit 0, no write.

## Questions for User

None — the manager already decided issues 3, 6 and 8; the remaining LOW (Issue 11) is
disclosed and accepted. The rollout checklist (`./install.sh` + the scratch-project
live check) remains for the manager, as in round 1.
