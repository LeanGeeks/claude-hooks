# Task 59 — summary for the operator

**Show pending timers (`CronCreate` jobs and `ScheduleWakeup`) in the status line.**
Implemented, reviewed and rolled out on 2026-12-11. Two commits on `main`, not pushed: `c3fac07` (the feature)
and `6e94e40` (an installer fix found during the rollout). **Installed on the workstation** with
`./install.sh --yes` (twice, between epic-driver ticks) and **live-verified**: every item of the task's §Rollout
checklist passed. Reports in this directory: `59_open_questions_report.md`, `59_implementation_report.md`,
`59_review_report.md`, `59_fix_report.md`, `59_review_report_2.md`, `59_review_report_3.md`,
`59_fix_report_2.md`, `59_live_check_report.md`, `59_commit_report.md`.

## What landed

- **Hook `.claude/hooks/timers_hook.py` (new).** Mirrors each session's timers into
  `~/.claude/timers/<sha256(session_id)[:16]>.json`: `crons` (from `CronCreate`, `CronDelete` and a
  `CronList` reconcile) and the single `wakeup` (from `ScheduleWakeup`). Atomic writes under a bounded
  `fcntl` lock (gives up after ~2 s), fail-open (exit 0, no stdout, never blocks a tool call), 30-day
  sweep on every `SessionStart`, no empty mirror files. A `SessionStart` `startup`/`resume` drops
  session-only timers (the restart killed them).
- **`/clear`:** jobs and the pending wakeup survive, under a new session id. On `SessionEnd` `clear`
  the mirror is parked as `pending-clear-<sha256(cwd)[:16]>.json`; the `SessionStart` `clear` that
  follows (about 120–250 ms later) adopts it under the new key.
- **Status line segment `format_timers_segment()`** in `statusline.py`, between the cache cell and the
  quota segments: `⏰ 17:02 "label"` for one timer, `⏰ 3 · next 17:02 "…"` for several, `⏰ due "…"` for
  one that is overdue without having fired. Fired timers are found in the transcript tail and dropped
  in memory; the status line never writes the mirror. The whole segment is exception-isolated, so it
  cannot take the rest of the line down.
- **Installer:** the `statusline` feature now ships the hook module, creates `~/.claude/timers/` and
  wires three guarded entries (`PostToolUse` on `CronCreate|CronDelete|CronList|ScheduleWakeup`,
  `SessionStart`, `SessionEnd`). The probe requires the module and its wiring, so existing installs
  show as needing the update. Uninstall removes all three.
- **Installer fix (`6e94e40`):** `feature_telegram_install` replaced the whole `PostToolUse` and
  `Notification` arrays, which dropped the timers `PostToolUse` entry that the statusline feature had
  just added. It now appends, like amux, keep-awake and statusline. Found by diffing the live
  `settings.json` against its pre-install backup; the installer had reported success.
- **Open questions O1–O3 answered by live experiment** on Claude Code 2.1.341 (F7–F10 in the task
  file; evidence in `59_open_questions_report.md`): a second `ScheduleWakeup` replaces the first; a
  `/loop` wakeup is itself a `CronList`-visible cron job, which the reconcile must not double-count;
  subagents have the cron tools and their hook payloads carry the parent's `session_id`.

## Review trail

Experiments (opus) → Implementer (opus) → Review (sonnet: PASS, 3 MEDIUM + 7 LOW, mutation-tested) →
Fixer (sonnet: 9 fixed, 1 documented, 8 mutation proofs) → re-review (sonnet: PASS, no new issues) →
full suite run by the manager on the final tree → commit `c3fac07` → first install → **defect found in
the live settings** → Fixer (sonnet: installer fix + 5 regression tests) → third review (sonnet: PASS)
→ full suite again → commit `6e94e40` → second install → live check (opus: all items PASS).

## Test results

- Full suite, `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py`, on the final tree:
  **3674 tests, OK, 2 skipped, exit 0**. Baseline measured the same day on the untouched tree: 3617.
  The 57 added suite tests are 43 in `tests/test_unit_timers_hook.py` and 14 in
  `tests/test_unit_installer.py`.
- `python3 .claude/statusline/test_timers.py -v`: 40 tests, OK (standalone script, outside
  `run_all_tests.py` like the other statusline scripts). The seven existing status line scripts: OK.
- `py_compile` on every changed file and `bash -n install.sh`: clean.
- Every test added in the fix passes, and the load-bearing tests from the first pass, was shown to go
  red against a deliberately broken implementation and green after restoring it.

## Rollout record

- `./install.sh --yes`, 03:21 local, on `c3fac07`: exit 0, no warnings, but the live `settings.json`
  held the timers entries on `SessionStart` and `SessionEnd` only (the telegram defect above). The
  feature was inert, not harmful.
- `./install.sh --yes`, 04:10 local, on `6e94e40`: exit 0, no warnings. The live `settings.json` has
  20 hook entries: the 17 previous ones unchanged and in their original order, plus the three timers
  entries, each exactly once. No other setting changed. The manifest's revision is `6e94e40`.
- The nine epic-driver ticks from 03:20 to 04:40 all finished normally.
- **Live check** (`59_live_check_report.md`), in a scratch project against the installed files, with
  your user-level hooks left out so Telegram stayed quiet: one-shot appears within 0.5 s of the
  `CronCreate` and is gone at the first render after firing; `⏰ 2 · next HH:MM "…"` for several,
  soonest first; `CronDelete` removes; `CronList` neither loses nor double-counts; a `/loop` wakeup
  shows, survives a `CronList` and disappears after firing; `/clear` keeps the timers (park adopted
  under the new session id in 122 ms); exit deletes the mirror and a resumed session shows nothing;
  a timer overdue while the agent was busy shows `⏰ due "…"` and disappears once it fires.

## Not met

- **The "under 50 ms" hook target (§A) is not met.** The bare interpreter alone costs 41–60 ms on
  this workstation and the hook measures about 90–130 ms median depending on load; its own work is
  about 16–30 ms on top of the interpreter and `json`/`hashlib` imports. The shipped
  `keep_awake_hook.py` no-op measures about 140–190 ms. Details: I6 in the task file. Whether to
  re-spec the target is your decision; §A's sentence is unchanged.

## Open for you

1. **The 50 ms target** — accept the measured number or re-spec it (I6).
2. **Targeted `--only` updates drop other features' entries** (pre-existing; review 3, Issue 12).
   Ownership in the installer's merge is keyed by event and script, and `notification_hook.py` is
   wired by telegram, amux and keep-awake. `./install.sh --only telegram --yes` (or keep-awake) on a
   full install would remove the other owners' `permission_prompt` entries. A full `--yes` replay,
   which re-runs every feature, does not trigger it. Avoid `--only` on the workstation until this is
   fixed or documented.
3. **Sessions in this checkout still show no status line at all.** This repo's
   `.claude/settings.json` points `statusLine` at a path that does not exist (pre-existing, left for
   you as the task says). Timers show in every other project.
4. **Smaller leftovers, none from this task's design:** `keep_awake_hook.py` has the unbounded lock
   wait that `timers_hook.py` does not have; two `docs/installer.md` blocks are stale
   (`permission-hooks` claims hook entries it does not wire, `amux` lists none of its); Claude Code
   rounds a recurring job's `nextFireAt` to whole milliseconds below the minute, so the `HH:MM` shown
   for a recurring job is the floor of the real fire time.

## Known edges (accepted, in the task file)

- Two sessions in one directory running `/clear` within about 250 ms of each other, adopting in the
  opposite order: one can show the other's timers until its next reconcile or firing (I2).
- A hand-edited mirror holding an absurdly large numeric time blanks the `⏰` segment; the rest of
  the status line is unaffected.

## Left behind on the machine

- `/tmp/task59-oq/` (scratch project, logs and pane captures from the experiments and the live
  check), `/tmp/task59_backup/` (the pre-install `settings.json`, status line and manifest),
  `/tmp/task59_*.log` (test and install logs). Safe to delete.
- One entry, `projects["/tmp/task59-oq/scratch"]`, in `~/.claude.json` from accepting the scratch
  project's trust dialog. Harmless.
