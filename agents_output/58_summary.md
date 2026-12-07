# Task 58 — summary for the operator

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

**Retire finished driver sessions, and garbage-collect old amux state.**
Implemented 2026-12-05/06 in the working tree and committed (single commit, `feat(amux):
retire finished driver sessions and gc old amux state (task 55)` — see `git log --oneline -1`
for the hash; this file is part of that commit). Not installed: the live epic-037 driver runs
the previous install (`dcaa9d5-dirty` stamps); the operator installs between ticks.

## What landed

- **A — the driver retires finished worker sessions.** New `retired` session status. A tick runs
  `amux-spawn stop <name>` on a live, non-driver session whose step is `done`, that is idle (no
  turn open, no permission pending, not in a pane mode), unattached (unknown attachment blocks),
  with nothing in flight, queued, unconfirmed in the outbox, no rotation under way, and quiet for
  ≥ 1 h (`RETIRE_AFTER_S = 3600`, the 1 h cache bucket). Failure records `retire_error` with no
  alarm and retries next tick (the `reap` pattern). Reconcile keeps `retired` with **no** `died`
  fact; a session someone starts by hand flips back to `live`. Policy: `retired` with a handle
  behaves like `dead` (resume in place — cheaper than a rotation); dead **or** retired with no
  handle spawns the next generation, seeded with the previous generation's transcript path when
  one was recorded (and an honest "no transcript pointer was recorded" line when not — the shape
  all 28 legacy dead records of the live 037 run are in). `session_id`/`transcript_path` are
  copied from the handle into the record at launch/first reconcile and filed in `rec.history` on
  generation change. `epic-driver status` shows a RETIRED group (name, step key, `retired_at`)
  and counts them in the summary line.
- **B — `amux-spawn stop <handle>`.** Stops the tmux session (`amux stop`, kill-pane fallback),
  keeps handle + registration + `meta.json` so `resume` works afterwards; refuses
  `running`/`stuck` without `--force` (same guard as `rm`); appends
  `{"event": "stopped", "by": <caller>}` (Claude handles only); `--json {name, state_at_stop,
  stopped}`. The dying process's `session_end` does **not** latch `terminated` for a later resume
  (50-02's reducer fix), pinned by a stop → resume → `running` test through the real CLI.
- **C — `amux-spawn gc [--dry-run] [--json] [--older-than 14d] [--idle-report 24h]
  [--registrations]`.** Handles are removed only when the tmux session is absent **and** last
  activity (newest of handle mtime, last lifecycle event ts, transcript mtime) is past the
  cutoff, via `cmd_rm`'s non-force path (Codex artifacts included). Orphan lifecycle logs (no
  handle) past the cutoff are deleted. Plain amux registrations are pruned **only** with
  `--registrations` (C.3, pending your confirmation — see below). It never touches anything with
  a tmux session, a handle an enabled driver run lists as `live`/`spawning`/`resuming`
  (`active.json` → `state.json`), or `~/.claude/projects/**`. Running sessions idle longer than
  `--idle-report` with nobody attached are reported (name, workspace, idle time, driver-owned),
  never acted on. Exit 0 when there is nothing to do.
- **D — timer + installer.** `claude-amux-gc.service` (`Type=oneshot`, `ExecStart=%h/.local/bin/
  amux-spawn gc --registrations`) and `claude-amux-gc.timer` (`OnCalendar=daily`,
  `Persistent=true`, `RandomizedDelaySec=1h`), written by the **amux** feature behind the
  `amux-gc` sub-toggle — **enabled by default** (probe via `ext_systemd_is_enabled`; a manifest
  recorded `false` keeps it off). Uninstall disables and removes both units. `docs/installer.md`
  and `docs/amux-spawn-agent-reference.md` updated.

## Review trail

Implementer (opus) → Review (sonnet: PASS, 1 MEDIUM + 6 LOW + doc-drift note, mutation-tested)
→ Fixer (sonnet: all fixed, 3 new tests) → re-review (sonnet: PASS, no new issues, fixes
mutation-verified). Reports: `58_implementation_report.md`, `58_review_report.md`,
`58_fix_report.md`, `58_review_report_2.md` in this directory.

## Test results

- Full suite, `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py`: **3447 tests, OK,
  2 skipped, exit 0** (baseline 3444 = pre-task tree incl. the uncommitted cache-probe module's
  60 tests; +38 new task-58 tests: 35 implementer + 3 fixer). Run independently by implementer,
  fixer and reviewer; reviewer's final run was after its last tree write, with sha256-verified
  mutation restores.
- Modules: unit_epic_driver 597 OK · unit_amux_rm 40 OK · unit_amux_resume 68 OK ·
  unit_installer 231 OK. `py_compile` clean; `bash -n install.sh` clean. `install.sh` was never
  executed; nothing under `~/.claude`, `~/.local`, `~/.config` was written.

## What you must do

1. **Install between ticks** (don't install mid-tick, 50-12 O-3; no hand edits to installed
   files — `--yes` replays the manifest and rewrites them):

   ```
   ./install.sh --yes
   ```

   The old manifest has no `amux-gc` key, so the sub-toggle defaults ON and the timer is enabled
   (this exact replay branch is pinned by a test). Verify:

   ```
   systemctl --user list-timers | grep claude-amux-gc
   ```

2. **First gc run by hand, dry:** read the lists before the timer's first real pass —

   ```
   amux-spawn gc --dry-run                 # handles (~225 candidates) + orphan logs (~310)
   amux-spawn gc --dry-run --registrations # adds C.3: ~1372 plain registrations
   ```

   Output goes one line per action plus a summary; `--json` gives
   `{removed, orphans, registrations, idle}`. The idle report (detached sessions idle > 24 h) is
   printed in both modes. Timer output lands in `journalctl --user -u claude-amux-gc`.

3. **C.3 confirm or strike.** Registration pruning is ON in the timer unit only. To strike it
   after reading the dry-run: remove ` --registrations` from the `ExecStart` in the installed
   `~/.config/systemd/user/claude-amux-gc.service` **and** the template in `install.sh`
   (`_install_amux_gc_units`), then `systemctl --user daemon-reload` — no other code change
   (both edits are one line; say the word and the repo side gets committed).

4. **Watch 037 pick it up** (its next tick after the install): done-step sessions go `retired`
   within a tick of an hour's quiet (RAM freed, `amux stop`), `epic-driver status` lists them
   under RETIRED; an event to a retired session resumes the same conversation; an event to one
   of the handle-less records (the 18 you removed by hand) spawns the next generation — seeded
   with the old transcript path when recorded, otherwise the explicit no-pointer line (those
   records predate the identity fields, so most will say no pointer was recorded; `claude -r
   <session-id>` still reaches any of them by hand).

## Out of scope / not done here

- `epic-driver disable` unchanged (D4): it stops the timer and leaves sessions alone.
- h02 and other hosts get the timer at their next `./install.sh --yes` (task 52's checkout).
- The "Done when" live items (037 retiring, timer in `list-timers`, first real gc pruning the
  stale stores to ~14 days) are yours to verify after the steps above.
