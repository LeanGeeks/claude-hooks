# Task 59 — summary for the operator

**Show pending timers (`CronCreate` jobs and `ScheduleWakeup`) in the status line.**
Implemented 2026-12-11 in the working tree, reviewed twice, full suite green, committed on `main`
(see `git log --oneline -1` for the hash; this file is part of that commit). At commit time nothing is
installed: `./install.sh --yes` has not been run, so live sessions do not show `⏰` yet.

## What landed

- **Hook `.claude/hooks/timers_hook.py` (new).** Mirrors each session's timers into
  `~/.claude/timers/<sha256(session_id)[:16]>.json`: `crons` (from `CronCreate`, `CronDelete` and a
  `CronList` reconcile) and the single `wakeup` (from `ScheduleWakeup`). Atomic writes under a bounded
  `fcntl` lock (gives up after ~2 s), fail-open (exit 0, no stdout, never blocks a tool call), 30-day
  sweep on every `SessionStart`, no empty mirror files. A `SessionStart` `startup`/`resume` drops
  session-only timers (the restart killed them).
- **`/clear`:** jobs and the pending wakeup survive, under a new session id. On `SessionEnd` `clear`
  the mirror is parked as `pending-clear-<sha256(cwd)[:16]>.json`; the `SessionStart` `clear` that
  follows (130–250 ms later) adopts it under the new key.
- **Status line segment `format_timers_segment()`** in `statusline.py`, between the cache cell and the
  quota segments: `⏰ 17:02 "label"` for one timer, `⏰ 3 · next 17:02 "…"` for several, `⏰ due "…"` for
  one that is overdue without having fired. Fired timers are found in the transcript tail and dropped
  in memory; the status line never writes the mirror. The whole segment is exception-isolated, so it
  cannot take the rest of the line down.
- **Installer:** the `statusline` feature now ships the hook module, creates `~/.claude/timers/` and
  wires three guarded entries (`PostToolUse` on `CronCreate|CronDelete|CronList|ScheduleWakeup`,
  `SessionStart`, `SessionEnd`). The probe requires the module and its wiring, so existing installs
  show as needing the update. Uninstall removes all three.
- **Open questions O1–O3 answered by live experiment** on Claude Code 2.1.341 (F7–F10 in the task
  file; evidence in `59_open_questions_report.md`): a second `ScheduleWakeup` replaces the first; a
  `/loop` wakeup is itself a `CronList`-visible cron job, which the reconcile must not double-count;
  subagents have the cron tools and their hook payloads carry the parent's `session_id`.

## Review trail

Experiments (opus) → Implementer (opus) → Review (sonnet: PASS, 3 MEDIUM + 7 LOW, mutation-tested) →
Fixer (sonnet: 9 fixed, 1 documented, 8 mutation proofs) → re-review (sonnet: PASS, no new issues,
10 mutation runs) → full suite run by the manager on the final tree, after the last write. Reports:
`59_open_questions_report.md`, `59_implementation_report.md`, `59_review_report.md`,
`59_fix_report.md`, `59_review_report_2.md` in this directory.

## Test results

- Full suite, `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py`: **3669 tests, OK,
  2 skipped, exit 0** (965.8 s). Baseline measured the same day on the untouched tree: 3617. The 52
  added suite tests are 43 in `tests/test_unit_timers_hook.py` and 9 in
  `tests/test_unit_installer.py`.
- `python3 .claude/statusline/test_timers.py -v`: 40 tests, OK (standalone script, outside
  `run_all_tests.py` like the other statusline scripts). The seven existing status line scripts: OK.
- `py_compile` on every changed file and `bash -n install.sh`: clean.
- Every test added in the fix pass, and the load-bearing tests from the first pass, were shown to go
  red against a deliberately broken implementation and green after restoring it.

## Not met

- **The "under 50 ms" hook target (§A) is not met.** The bare interpreter alone costs 41–60 ms on
  this workstation and the hook measures about 90–130 ms median depending on load; its own work is
  about 16–30 ms on top of the interpreter and `json`/`hashlib` imports. The shipped
  `keep_awake_hook.py` no-op measures about 140–190 ms. Details: I6 in the task file. Whether to
  re-spec the target is your decision; §A's sentence is unchanged.

## Known edges (accepted, in the task file)

- Two sessions in one directory running `/clear` within about 250 ms of each other, adopting in the
  opposite order: one can show the other's timers until its next reconcile or firing (I2).
- A hand-edited mirror holding an absurdly large numeric time blanks the `⏰` segment; the rest of
  the status line is unaffected.
- `keep_awake_hook.py` has the same unbounded lock wait this task removed from `timers_hook.py`. It
  was left alone because it belongs to task 44.

## For you to do

1. **Install**, between epic-driver ticks (the timer fires every 10 minutes at :00, :10, …):

   ```
   ./install.sh --yes
   ```

   `--yes` replays the recorded manifest: every installed hook, `amux-spawn` and the status line
   matched the checkout before this task, so the statusline feature is the only change it deploys.
   Running sessions pick up the new hook entries without a restart. Verify:

   ```
   ls ~/.claude/hooks/timers_hook.py ~/.claude/timers
   ```

2. **Live check in a scratch project outside this repo** (this checkout's `.claude/settings.json`
   points `statusLine` at a path that does not exist, so sessions here never show the installed
   status line — a pre-existing issue, left for you):
   - `CronCreate` a one-shot two minutes out: `⏰ HH:MM "…"` appears within 30 s and is gone at the
     refresh after it fires;
   - a recurring job shows its next fire time, and `CronDelete` removes it;
   - `ScheduleWakeup` in a `/loop` shows and disappears after it fires;
   - `/clear` keeps the timers on screen; restarting with `claude -r` clears the segment.
