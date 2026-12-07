# Implementation Report — Task 58: Retire finished driver sessions, and garbage-collect old amux state

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

## Summary

All four parts are implemented and the full suite is green (3444 tests, 2 skipped, 0 failures;
35 of them new). The epic driver gains a `retired` session status with an
`EFFECT_RETIRE` maintenance pass that runs `amux-spawn stop <name>` on finished, quiet worker
sessions (part A); `amux-spawn` gains the `stop` subcommand (part B) and the `gc` subcommand over
the three stores (part C), with `--registrations` (C.3) behind its own flag but wired ON in the
timer; `install.sh` writes `claude-amux-gc.{service,timer}` as part of the amux feature behind a
new `amux-gc` sub-toggle that is enabled by default (part D). Tests were added to the four
existing modules the task named; no new test module was created.

## Files Created

None (the task is single-file plus edits; the report file itself aside).

## Files Modified

- `.claude/hooks/epic_driver_lib.py` — part A: `SESSION_RETIRED`, `RETIRE_AFTER_S`,
  `STOP_TIMEOUT_S`, `ITEM_PRIOR`; `retire_blocked()` (the six conditions, pure);
  `_Dispatch.retire()` (the effect-bearing pass, after `reap()`); `EFFECT_RETIRE` +
  `run_effect` + `EFFECT_MAX_S` + `World.stop`/`RealWorld.stop` + `stop_args`;
  `_reconcile_liveness` keeps `retired` without a `died` fact, flips `retired`+alive to `live`,
  and copies `session_id`/`transcript_path` off the handle into the record;
  `SessionFacts.has_handle`; `choose_action`'s no-handle branch (dead/retired without a handle ⇒
  `ACT_SPAWN_NEXT` seeded with the prior transcript); `spawn_next`/`spawn` build the
  `prior_transcript` item and file the old generation's identity in `rec.history`;
  `status_data`/`render_status` show a RETIRED group and count them in the summary line.
- `.claude/bin/amux-spawn` — part B: `cmd_stop` (refuses running/stuck without `--force`,
  `amux stop` with a kill-pane fallback, keeps handle/registration/meta.json, appends the
  `{"event": "stopped", "by": caller}` lifecycle event, `--json {name, state_at_stop, stopped}`),
  `_amux_stop`, and a fail-soft `lifecycle_events` import. Part C: `cmd_gc` with
  `--dry-run/--json/--older-than/--idle-report/--registrations`, `_reap_handle` (cmd_rm's removal
  core extracted so gc reuses the non-force path incl. Codex artifacts), `_handle_activity_epoch`,
  `_lifecycle_last_epoch`, `_driver_run_names`, `_tmux_attached`, `_parse_gc_duration`; parser
  entries and `main` dispatch for `stop` and `gc`.
- `.claude/hooks/lifecycle_events.py` — `EVENT_STOPPED = "stopped"` (deliberately NOT in
  `EVENT_TYPES`: it is not a hook event) and a `by=` field on `make_event`/`append_event`.
- `install.sh` — part D: `_install_amux_gc_units` (heredoc units like the epic-driver writer,
  enable-priority logic like questions-listen), called from `feature_amux_install`;
  `feature_amux_writes`/`_suboptions` list the units/toggle; uninstall disables and removes them;
  `feature_amux_gc_probe` via `ext_systemd_is_enabled`; `VALID_SUBOPTIONS`, the parent mapping and
  the enable/disable cases for `amux-gc`; `suboption_amux_gc_{title,writes,default}` and a generic
  `_suboption_default` consulted by `_selector_init` and `_compute_plan_manifest_replay` (jq
  reads switched to an explicit null test — jq's `//` swallows a recorded `false`).
- `tests/fake_amux_env.py` — the fake amux implements `stop` (tmux session goes, `.env`/`meta.json`
  stay) so the real CLI can be driven end to end.
- `tests/test_unit_epic_driver.py` — `DispatchWorld.stop`; `TestRetire` (10 tests: retire happens,
  each condition blocks on its own, paused, failure records `retire_error` with no alarm and
  retries, reconcile semantics, handle-identity copy, retired-with-handle policy, no-handle
  spawn-next with the transcript in the seed and `rec.history`, the status screen group).
- `tests/test_unit_amux_rm.py` — `TestStop` (7 tests) and `TestGc` (10 tests), including the
  three-clock activity rule, orphan logs, `--registrations` gating, driver-live protection,
  `--dry-run`, the idle report and the usage error.
- `tests/test_unit_amux_resume.py` — `TestStopResumeRunning`: the 50-02 check (stop → dying
  `session_end` → resume → resumed prompt's `turn_start` → `status` reads `running`), plus the
  busy-refusal against the fake amux stack.
- `tests/test_unit_installer.py` — `TestAmuxGcFeature` (6 tests: units written with
  `--registrations` in ExecStart, default-on, recorded-false keeps it off, uninstall removes them,
  the probe reads the timer's enabled state, enable/disable subcommands, registry wiring). One
  existing epic-driver assertion tightened: it asserted no `ext_systemd_enable` in the whole run,
  which the amux prerequisite's gc timer now legitimately trips; it now asserts no *epic-driver*
  unit was enabled.
- `docs/installer.md` — the sub-toggle table/counts and the amux writes row list `amux-gc` (the
  doc enumerates toggles, so it would otherwise drift).

## Verification

- Compile/import: PASS — `python3 -m py_compile` on every changed Python file; `bash -n
  install.sh`; both `epic_driver_lib` and the amux-spawn CLI import cleanly (module-load smoke
  test); the reducer verified by hand against the stop → session_end → turn_start sequence
  (`state_hint: running`, latch clear).
- Tests (all via `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py …`, foreground):
  - `--module unit_epic_driver`: 596 passed (586 before + 10 new).
  - `--module unit_amux_rm`: 39 passed (22 before + 17 new).
  - `--module unit_amux_resume`: 68 passed (66 before + 2 new).
  - `--module unit_installer`: 230 passed (224 before + 6 new, 1 assertion tightened as above).
  - `--module unit_lifecycle_events`, `unit_claude_reducer`, `unit_amux_spawn`, `unit_amux_reads`,
    `unit_spawn_producer`: all OK.
  - Full suite: `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py` → **"Ran 3444
    tests … OK (skipped=2)"**, exit 0 — no failures. (The count includes the uncommitted
    cache-probe module registered in `tests/run_all_tests.py` by parallel work, 60 tests, plus
    this task's 35 new tests; the 2026-11-25 baseline of 3100 predates other landed commits.)
- Installed (install.sh --yes re-run): **no — not applicable / deliberately not done.** Task 58's
  own rollout section and the operating constraints forbid running install.sh (epic-037 runs live
  on the installed driver; the operator installs between ticks). Everything install-related is
  verified under `CLAUDE_INSTALL_NO_EXTERNAL=1` with a throwaway HOME.

## Decisions

- **Where the retire check lives in the tick.** The six conditions are one pure function,
  `retire_blocked(ledger, state, key, rec, facts, reading, now, queued, sent)`, unit-tested on its
  own; the effect-bearing pass is `_Dispatch.retire()`, called from `plan_dispatch` after
  `d.reap()` and after every `session()` dispatch — so it sees the outbox and queue exactly as
  this pass planned them (a send planned this pass is an unconfirmed entry, and `sent=` blocks
  retire on top). The op follows invariant 5: COMMIT (`retiring_at` on the record) →
  `amux-spawn stop` → COMMIT (`status=retired`, `retired_at`; on failure `retire_error`, no alarm
  — the next tick retries, exactly like `reap_error`). `retire_blocked` treats unknown attachment
  and unknown pane-mode as blockers (reap's rule), and quiet as "the 1 h cache bucket expired
  (`cache_left_s <= 0`) OR the last `stop` lifecycle event is ≥ `RETIRE_AFTER_S` old".
- **How gc keeps off live-driver handles.** `_driver_run_names()` reads
  `$EPIC_DRIVER_STATE_ROOT` (else `~/.local/state/epic-driver`)/`active.json` — absent means no
  enabled run, since `epic-driver disable` removes it — then that run's `state.json`
  (`state_dir` from active.json). `protected` = every session name (parked included) whose record
  status is `live`, `spawning` or `resuming`; store 1 (handles) and store 3 (registrations) both
  skip those names. Store 2 (orphan logs) matches the task text: no handle + past the cutoff.
  Nothing anywhere touches `~/.claude/projects/**` (transcripts are only `stat`-ed).
- **Last-activity computation per store.** Handles: the newest of the handle file's mtime, the
  last lifecycle event's `ts` (bounded 8 KB tail read), and the transcript's mtime — so a session
  whose pane died yesterday but whose transcript was touched today stays. Orphan logs: the newest
  of the file mtime and the last event's `ts`. Plain registrations: the newest of the `.env` and
  `.meta.json` mtimes (the store's only clocks). A handle removed by this gc run keeps its log
  until a later run (the orphan scan uses the pre-run handle set — one run never cascades).
- **Timer / sub-toggle wiring.** Units are written by `_install_amux_gc_units` in the amux feature
  (epic-driver's heredoc style) and the timer is enabled through `ext_systemd_enable`, i.e. the
  same seam+linger path as questions-listen. "Enabled by default" is implemented one way
  everywhere: a new `suboption_<id>_default` helper (only `amux-gc`'s is `true`) is consulted by
  selector init and manifest replay when the key is *absent*, and by the install function when
  neither the manifest nor `FEATURE_SUBOPTION_STATES` decided — so a fresh machine, an old
  manifest and `--all` all land on "on", while a recorded `false` or an unticked selector stays
  off. The jq reads test `. == null` explicitly because jq's `//` swallows `false` (found by a
  test, not by review). The interactive `Na` key still toggles only a feature's first
  sub-option (pre-existing selector limitation, amux-autowrap keeps the key); `amux-gc` shows its
  state plus the `enable|disable amux-gc` hint, which is also the documented control.
- **stop's contract details.** The state check and the kill run under `SpawnLock` (resume's
  pattern — one critical section against a concurrent resume). A derived `terminated` session is
  a no-op success with `stopped: false` and **no** lifecycle marker (a marker would advance gc's
  activity clock for a no-op). The `stopped` event is written only after the tmux session is
  really gone, and only for Claude handles (the lifecycle log is a Claude artifact; the dying
  process's own `session_end` may follow — harmless, the 50-02 reducer fix clears the latch on
  the resumed `turn_start`, which `TestStopResumeRunning` drives end to end through the fake
  amux).
- **`--registrations` (C.3) isolation.** The flag alone gates store 3; without it gc never calls
  `amux rm` for a plain registration, and `--json` keeps the `registrations` key (empty) in both
  modes. The timer unit's ExecStart is `… gc --registrations`, so striking C.3 later is a
  one-line unit edit with no code change.

## Blockers

None for the code. Two rollout items are the operator's by design (the task's own Rollout
section): `./install.sh` between ticks has not been run (I must not run it — constraint 1), and
the first `amux-spawn gc --dry-run` by hand is the operator's review step before the timer's
first real run.

## Questions for User

None.
