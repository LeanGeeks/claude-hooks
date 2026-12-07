# Task 58 — Retire finished driver sessions, and garbage-collect old amux state

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

**Status:** implemented and reviewed; awaiting operator rollout (install between ticks, first `gc --dry-run`, C.3 confirm-or-strike) · **Type:** feature (epic driver + amux-spawn + installer) · **Created:** 2026-12-05 · **Rev:** 1

Found on 2026-12-05 in the acdn-workspace (epic-037 run). The operator's decisions are in §Decisions. Code
references are to `dcaa9d5`, which is what is installed (stamps `dcaa9d5-dirty`).

## Problem

**1. The driver never retires a worker session whose step is done.**
- On 12-05 the 037 run held 18 implementer/reviewer sessions (t3, t4-run-b, t8-rest, t9b, t10, t11-rest, t12,
  t14, w1, two each).
  - Every one of those steps was `done`, some since 12-01.
  - No step was in flight on them, and no outbox event to them was unconfirmed.
  - They used about 5 GB of RAM: 240–470 MB each.
- Idle sessions cost no tokens. Their transcripts are touched every 10 min, but only by metadata lines
  (`mode`, `permission-mode`, `session-owner`, …).
- `Dispatch.reap()` (`epic_driver_lib.py` ~7152) removes only *parked* generations, after a rotation. Nothing
  ends a session once its step is done, and `epic-driver disable` doesn't either.
- The operator closed the 18 by hand with `amux-spawn rm --force`.

**2. A dead session with no handle can't come back on its own.**
- `amux-spawn rm` deletes the handle (`~/.amux/spawn/<name>.json`). `amux rm` deletes the registration and
  `meta.json`.
- `choose_action` (§11.2) answers every dead record with `ACT_RESUME`, "resume in place (even cold)". Without
  a handle, `amux-spawn resume` fails, and the step stalls on a `resume_failed` alarm until someone intervenes.
- The 18 records above are `dead` with no handle right now. The t10 pair is the likely one to get an event
  again: 037's E1 steps are halted, waiting for the operator to reset them after the TS-79 fix (Q-022).
- `claude -r <session-id>` still resumes any of them by hand: transcripts are never deleted.

**3. amux state piles up across every workspace** (measured on the workstation, 12-05 ~19:00Z):

| Store | Total | Stopped and untouched for more than 14 days |
|---|---|---|
| Plain amux registrations, `~/.amux/sessions/<name>.{env,meta.json}` | 1497 | 1372 |
| amux-spawn handles, `~/.amux/spawn/<name>.json` | 250 | 225 |
| Lifecycle logs, `~/.amux/spawn/<name>.lifecycle.jsonl` | 557 | 310 have no handle: `rm` leaves the log behind |

`~/.amux` is only 25 MB. The cost is clutter, plus slower `amux ls`, `amux-spawn ls` and the dashboard, not disk.
Interactive sessions (for example `acdn-workspace-127`) have an amux registration but no amux-spawn handle.

## Decisions (operator, 2026-12-05)

- **D1. Retire means `amux stop`, and the handle is kept.** The process ends and the RAM is freed. The same
  conversation is resumable until the handle is pruned.
- **D2. Handles are removed 14 days after the session's last activity.** Transcripts are never deleted.
- **D3. Pruning runs from a daily systemd user timer**, installed by `install.sh`, so a new machine gets it
  from the normal install. It covers every workspace, whether or not an epic is enabled.
- **D4. `epic-driver disable` stays as it is**: it stops the timer and leaves the sessions alone. Retiring
  (part A) and gc (part C) clean up later.

## Design

### A. The driver retires finished worker sessions

A new session status, `SESSION_RETIRED = "retired"`. A tick retires the session `key` when **all** of these
hold:

1. `rec.status == "live"`, and the key's role is not `driver`.
2. The key's step (`_role_of(key)`) has status `done`, whether by check rc 0 or marked done.
3. `facts.alive`, `facts.status == ST_IDLE`, no `turn_open`, no `permission_pending`, and no `pane_in_mode`.
4. No client is attached. Unknown counts as attached, the same rule as `reap()`.
5. No step has `inflight.session == name`, no unconfirmed outbox entry is addressed to `name`,
   `queued_for(key)` is empty, and `rec.rotation` is null.
6. The session has been quiet for at least `RETIRE_AFTER_S = 3600` (the 1 h cache bucket): `cache_left_s` is
   `<= 0`, or else the time since its last turn ended is at least 3600 s.

The effect is a new `EFFECT_RETIRE`, which runs **`amux-spawn stop <name>`** (new subcommand, part B).
- On success, set `rec.status = "retired"` and `rec.retired_at`.
- On failure, record `retire_error`, raise no alarm, and retry next tick (as `reap_error` does).
- If the pass is paused, do nothing.

**Reconcile** (`_reconcile_liveness`):
- `retired` and not alive: stays `retired`, with **no `died` fact**.
- `retired` and alive (someone started it by hand): becomes `live`.

**Policy** (`choose_action`):
- `retired` with a handle: treat it like `dead`, so `ACT_RESUME`, or `ACT_SPAWN_NEXT` when a completed
  handoff exists. Resuming in place is cheaper than a rotation: one cold load of the context in both cases,
  but no handoff turn.
- **No handle** (gc removed it, or `amux-spawn rm` did), on a `dead` or `retired` record: `ACT_SPAWN_NEXT`,
  with no handoff, instead of a doomed resume. The seed prompt names the previous generation's transcript
  path (see the record fields below) so the new session can read back what it needs. This also covers today's
  18 hand-removed records.

**Record fields:** at launch, or at the first reconcile that sees the handle, copy `session_id` and
`transcript_path` from the handle into the session record. Keep them in `rec.history` when the generation
changes. They are the only pointer left once gc removes the handle.

**`epic-driver status`:** show retired sessions in their own group (name, step, `retired_at`), and count them
in the summary line.

### B. `amux-spawn stop <handle>`

- **Stops** the tmux session, either through `amux stop <name>` or by killing the pane.
- **Keeps** the handle, the amux registration and `meta.json`, so `amux-spawn resume` works afterwards.
- **Refuses** a session in state `running`/`stuck` unless given `--force`, like `rm`. The driver calls it
  without `--force`: its conditions already require idle.
- **Appends** a lifecycle event `{"event": "stopped", "by": "<caller>"}`.
- **Outputs** `--json {name, state_at_stop, stopped}`.
- **Check:** a `session_end` written by the dying process must not latch `terminated` for a later resume
  (50-02's reducer fix). Add a test that covers stop → resume → status `running`.

### C. `amux-spawn gc`

```
amux-spawn gc [--dry-run] [--json] [--older-than 14d] [--idle-report 24h]
```

It works across all workspaces (handles are name-global) and has three stores:
1. **amux-spawn handles.** A handle is removed when its tmux session is absent **and** its last activity is
   older than `--older-than`.
   - Last activity is the newest of: the handle file's mtime, the last lifecycle event's timestamp, and the
     transcript's mtime.
   - Removal reuses `cmd_rm`'s non-force path, so Codex artifacts are deleted the same way.
2. **Orphan lifecycle logs** (no handle) older than `--older-than`: delete them.
3. **Plain amux registrations** (no handle) whose session is absent and whose files are older than
   `--older-than`: `amux rm <name>`.
   - This extends D2 to the 1372 interactive-session registrations. It is the same clutter, and `claude -r`
     still covers them. The operator confirms or strikes this at review.

It **never**:
- stops or removes a session that has a tmux session, attached or not;
- removes a handle that an *enabled* epic-driver run's `state.json` lists as `live`, `spawning` or
  `resuming`;
- touches `~/.claude/projects/**` (transcripts).

It **reports, and doesn't touch**, running sessions idle for more than `--idle-report` with nobody attached:
name, workspace (cwd), idle time, and whether a driver run owns it.

**Output:** one line per action plus a summary. `--json` gives
`{removed: [...], orphans: [...], registrations: [...], idle: [...]}`. Exit 0 even when there is nothing to do.

### D. Timer and installer

- Add `claude-amux-gc.service` (`Type=oneshot`, `ExecStart=%h/.local/bin/amux-spawn gc`) and
  `claude-amux-gc.timer` (`OnCalendar=daily`, `Persistent=true`, `RandomizedDelaySec=1h`).
- `install.sh` writes them as part of the **`amux` feature**, as the driver writes its units
  (`install.sh` ~1307–1337). Add a sub-toggle `amux-gc`, **enabled by default**, with a probe that uses
  `ext_systemd_is_enabled`, like questions-listen.
- `feature_amux_writes` lists the two unit files, and uninstall disables and removes them.
- Run gc's output through the journal only. There's no notification, and the idle report is for reading on
  demand: `journalctl --user -u claude-amux-gc`.

## Out of scope

- Changing `epic-driver disable` (D4).
- Keep-warm, rotation and caps for sessions whose step is not done.
- h02 and other hosts: they get the timer at their next `./install.sh --yes` (see task 52 for h02's checkout).

## Tests

- **Driver unit tests** (`tests/test_unit_epic_driver.py`):
  - **Retire happens** when all six conditions hold.
  - **Retire is blocked** by each condition on its own: driver role, step not done, busy, attached,
    inflight, unconfirmed outbox, queued, rotation, still warm.
  - **Reconcile:** `retired` → no `died`; `retired` and alive → `live`.
  - **Policy:** retired with a handle → `ACT_RESUME`; dead or retired without a handle → `ACT_SPAWN_NEXT`,
    and the seed names the old transcript.
  - **Failures:** a retire failure records `retire_error` with no alarm.
- **amux-spawn tests:**
  - `stop` keeps the handle and meta, and refuses running sessions without `--force`.
  - stop → resume → `running`.
  - gc removes only stopped handles older than the cutoff, deletes orphan logs, and prunes plain
    registrations.
  - gc never removes anything with a tmux session, or a handle an enabled run lists as live.
  - `--dry-run` changes nothing.
- **Installer tests** (`tests/test_unit_installer.py`, run with `CLAUDE_INSTALL_NO_EXTERNAL=1`): units
  written, sub-toggle probe, uninstall removes them.

## Rollout

- `./install.sh` on the workstation, between ticks. Don't install mid-tick (50-12 O-3). Hand edits to
  installed files break the stamps.
- First gc run by hand with `--dry-run`. The operator reads the list, then the timer is enabled.
- The 037 run picks up retiring at its next tick. Its 18 handle-less records are covered by part A's no-handle
  rule.

## Done when

- **Retiring works on 037:** a done step's sessions are `retired` within one tick after an hour of quiet;
  `epic-driver status` lists them; RAM is freed.
- **Resume after retire works:** an event to a retired session resumes the same conversation, and an event to
  a handle-less record spawns the next generation, not `resume_failed`.
- **The timer is in place:** `systemctl --user list-timers` shows `claude-amux-gc.timer`, and the first real
  run prunes the stale stores in the table above to roughly the last 14 days.
