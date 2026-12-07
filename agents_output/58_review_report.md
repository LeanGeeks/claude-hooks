# Review Report — Task 58: Retire finished driver sessions, and garbage-collect old amux state

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

Reviewed: the uncommitted working-tree implementation of `tasks/58_retire_and_gc_idle_sessions.md`,
diff taken as `git diff -- <in-scope files>` (the unrelated cache-probe / architecture /
improvement-opportunities work in the tree was ignored throughout, per the brief). The implementer's
`agents_output/58_implementation_report.md` was treated as a map only; every claim was checked
against the code.

## Verdict: PASS

No BLOCKER or HIGH issues found. One MEDIUM issue (the no-handle seed renders a `None` transcript
path for exactly the legacy records the task says this feature covers) and several LOW issues /
notes below.

## Completeness Check

### Part A — the driver retires finished worker sessions (`.claude/hooks/epic_driver_lib.py`)

| Requirement | Status | Evidence |
|---|---|---|
| New status `SESSION_RETIRED = "retired"` | met | epic_driver_lib.py:5695-5698 |
| `RETIRE_AFTER_S = 3600` | met | epic_driver_lib.py:244-246 |
| Cond 1: `rec.status == "live"`, key not the driver | met | `retire_blocked` epic_driver_lib.py:6238-6246 (driver = `_role_of(key)[1] is None`, epic_driver_lib.py:4837-4839) |
| Cond 2: key's step status `done` | met | epic_driver_lib.py:6250-6254 (`ledger.has_step` + `DONE`) |
| Cond 3: alive + `ST_IDLE`, no `turn_open`, no `permission_pending`, no `pane_in_mode` | met | epic_driver_lib.py:6257-6262; `pane_in_mode is not False` also blocks unknown, the same caution as `pane_ready` (epic_driver_lib.py:5616-5620) |
| Cond 4: no client attached; unknown = attached (reap's rule) | met | epic_driver_lib.py:6263-6264; identical wording to `_Dispatch.reap` (epic_driver_lib.py:7307) |
| Cond 5: no `inflight.session == name`, no unconfirmed outbox to `name`, `queued_for(key)` empty, `rec.rotation` null | met | epic_driver_lib.py:6265-6272; schema fields verified (`outbox.session`/`confirmed_at` epic_driver_lib.py:6498-6502; `inflight.session` epic_driver_lib.py:6517); a pass-local `sent` guard on top (epic_driver_lib.py:6236) |
| Cond 6: quiet ≥ 3600 s via `cache_left_s <= 0` or ≥ 3600 s since last turn end | met | epic_driver_lib.py:6273-6277; last turn end = newest `stop` lifecycle event (`_events_of(reading, "stop")` sorts ascending, epic_driver_lib.py:4159-4167) |
| Paused pass does nothing | met | epic_driver_lib.py:7332-7333; test `test_a_paused_pass_retires_nothing` |
| `EFFECT_RETIRE` runs `amux-spawn stop <name>` | met | `stop_args` → `["stop", name, "--by", "epic-driver"]`, never `--force` (epic_driver_lib.py:5815-5818); `World.stop`/`RealWorld.stop` with `STOP_TIMEOUT_S=60` (epic_driver_lib.py:222, 905-906); `run_effect` branch (epic_driver_lib.py:7477-7478); `EFFECT_MAX_S` entry (epic_driver_lib.py:7486); `d.retire()` called from `plan_dispatch` after every `session()` dispatch and after `reap()` (epic_driver_lib.py:7410-7413) |
| Success → `status=retired` + `retired_at` | met | epic_driver_lib.py:7356-7360 (also clears `retire_error`, pops `retiring_at`); test `test_retire_happens_when_all_six_conditions_hold` |
| Failure → `retire_error`, no alarm, retried next tick | met | epic_driver_lib.py:7361-7364; test `test_a_retire_failure_records_the_error_and_raises_no_alarm` (asserts `self.conds(...) == []` and a successful retry next tick) |
| Reconcile: retired + not alive stays retired, NO `died` fact | met | epic_driver_lib.py:4987-4997 (the dead branch only fires for `old == "live"`); asserted in `test_retire_happens…` (re-reconcile keeps `retired`, `died` False) |
| Reconcile: retired + alive → live | met | epic_driver_lib.py:4984-4986 (`old != "live"` → `live`); test `test_a_retired_session_someone_started_again_reconciles_back_to_live` |
| Policy: retired with handle like dead (ACT_RESUME, or ACT_SPAWN_NEXT on completed handoff) | met | `choose_action` epic_driver_lib.py:6193-6201 (handoff branch first, then resume); tests `test_retired_with_a_handle_resumes_like_dead` (both shapes) |
| Policy: dead-or-retired without handle → ACT_SPAWN_NEXT, seed names previous generation's transcript | partially met | epic_driver_lib.py:6195-6199 + `spawn_next` epic_driver_lib.py:6919-6933 (no handoff ⇒ `prior` item with `transcript_path`/`session_id`); `ITEM_PRIOR` renderer epic_driver_lib.py:6099-6106; test `test_dead_or_retired_without_a_handle_spawns_the_next_generation`. Gap for records that never had identity recorded — Issue 1 |
| `session_id`/`transcript_path` copied from handle at launch or first reconcile; kept in `rec.history` on generation change | met | copy at the first reconcile that sees the handle (epic_driver_lib.py:4998-5007; new records start `None`, epic_driver_lib.py:6821-6822); `history` append on gen change (epic_driver_lib.py:6806-6813); tests `test_the_reconcile_copies_the_handle_identity_into_the_record`, `test_the_new_generation_gets_the_new_handle_identity_at_the_next_reconcile`, plus the `history` assertion in the no-handle test |
| `epic-driver status`: retired group + summary count | met | `status_data` marks rows (epic_driver_lib.py:9333-9334); `render_status` appends `· N retired` to the summary line (epic_driver_lib.py:9363-9365) and a RETIRED group with key/name/`retired_at` (epic_driver_lib.py:9387-9392); test `test_the_status_screen_has_its_own_retired_group_and_count`. Note: the "step" is shown via the row key (`role:step`), not a separate column |

### Part B — `amux-spawn stop` (`.claude/bin/amux-spawn`)

| Requirement | Status | Evidence |
|---|---|---|
| Stops the tmux session (`amux stop`, pane-kill fallback) | met | `cmd_stop` amux-spawn:3373-3385 (`_amux_stop` → `tmux_kill_session` fallback → error exit 1 if it survives); `_amux_stop` amux-spawn:3332-3367 mirrors `_amux_rm`'s fail-soft style |
| Keeps handle + registration + `meta.json` | met | `cmd_stop` never calls `delete_handle`/`_amux_rm`; tests `test_stop_keeps_handle_registration_and_meta`, `test_stop_resume_running` (handle + `.env` + `meta.json` + `claude_session_id` survive) |
| Refuses running/stuck without `--force`, like rm | met | amux-spawn:3352-3359 — same triple (`running/stuck/spawning`) and wording as `cmd_rm`'s guard (amux-spawn:3283-3291); check runs under `SpawnLock` with a re-read handle; tests `test_stop_refuses_running_without_force` (+ real-env `test_stop_is_refused_while_the_session_is_busy`), `test_stop_force_stops_a_running_session` |
| Appends `{"event": "stopped", "by": caller}` | met | amux-spawn:3460-3466 (`--by`, default `$USER` else `manual`); written only after the tmux session is really gone; a derived-terminated no-op writes no marker (amux-spawn:3362-3366, tested) |
| `--json {name, state_at_stop, stopped}` | met | amux-spawn:3473-3474; parser entry amux-spawn:4150-4167; `main` dispatch amux-spawn:4256-4261; test `test_stop_json_output` |
| stop → resume → `running` test over the real code path | met | `TestStopResumeRunning` in `tests/test_unit_amux_resume.py`: spawns through the fake amux env, runs the real `cmd_stop`, simulates the dying `session_end` + `terminated` handle, runs the real `cmd_resume` (asserts the exact `--resume <session_id>` argv), then the resumed `turn_start`, and asserts real `status` reads `terminated` → `running` — the 50-02 reducer behavior pinned end to end |
| `cmd_rm` behavior preserved after the `_reap_handle` extraction | met | amux-spawn:3309-3330 + `_reap_handle` amux-spawn:3335-3355 — guard, derive, output unchanged; steps 1-3 equivalent to the pre-image |

### Part C — `amux-spawn gc`

| Requirement | Status | Evidence |
|---|---|---|
| Flags `--dry-run --json --older-than 14d --idle-report 24h` | met | amux-spawn:4169-4192 (defaults `GC_DEFAULT_OLDER_THAN="14d"`, `GC_DEFAULT_IDLE_REPORT="24h"`); `_parse_gc_duration` rejects garbage/zero with exit 2 (tested) |
| Handles removed only when tmux absent AND last activity (newest of handle mtime, last lifecycle ts, transcript mtime) older than cutoff | met | amux-spawn:3690-3713; `_handle_activity_epoch` amux-spawn:3540-3554; three-clock test `test_handle_activity_is_the_newest_of_the_three_clocks` |
| Removal reuses `cmd_rm`'s non-force path incl. Codex artifacts | met | `_reap_handle` (see Part B); gc calls it directly (amux-spawn:3703) |
| Orphan lifecycle logs (no handle) past cutoff deleted | met | amux-spawn:3715-3736 (activity = max(mtime, last event ts)); test `test_deletes_orphan_logs_past_the_cutoff` (also proves a tracked log survives) |
| Plain registrations pruned ONLY under `--registrations` | met | amux-spawn:3739-3768 (the flag gates before any action; the `registrations` key is always present in JSON); test `test_registrations_only_with_the_flag`; mutation-verified (see Suite results) |
| Never a tmux-session owner (attached or not) | met | amux-spawn:3695-3696 (store 1), 3750-3751 (store 3); the idle report never acts; tests `test_removes_only_stopped_handles_past_the_cutoff`, `test_a_registration_with_a_live_tmux_session_is_never_pruned`. Tiny check-then-act window — Note 8 |
| Never a handle an enabled run lists as live/spawning/resuming | met | `_driver_run_names` amux-spawn:3570-3603 (reads `$EPIC_DRIVER_STATE_ROOT` else `~/.local/state/epic-driver`/`active.json` → `state.json`; `disable` really removes `active.json`, epic_driver_lib.py:9881); protected names skipped in stores 1 and 3; test `test_a_handle_a_live_driver_run_lists_is_never_removed` |
| Never `~/.claude/projects/**` | met | transcripts are only `stat`-ed (`lib.transcript_mtime`); no deletion path reaches them |
| Idle report: report-only, name/workspace/idle/driver-owned, running detached idle > `--idle-report` | met | amux-spawn:3771-3797; unknown attachment counts as attached (not reported); test `test_the_idle_report_names_detached_idle_sessions` |
| One line per action + summary; `--json {removed, orphans, registrations, idle}`; exit 0 when nothing to do | met | amux-spawn:3799-3812; JSON carries an extra `dry_run` key (additive); test `test_nothing_to_do_exits_0` |

### Part D — timer and installer (`install.sh`, `docs/installer.md`)

| Requirement | Status | Evidence |
|---|---|---|
| `claude-amux-gc.service`: Type=oneshot, `ExecStart=%h/.local/bin/amux-spawn gc --registrations` | met | install.sh:797-804 (exact unit text pinned by `_AMUX_GC_SERVICE_LINES` in `tests/test_unit_installer.py`) |
| `claude-amux-gc.timer`: OnCalendar=daily, Persistent=true, RandomizedDelaySec=1h | met | install.sh:806-817 (pinned by `_AMUX_GC_TIMER_LINES`) |
| Written as part of the amux feature | met | `_install_amux_gc_units` called from `feature_amux_install` (install.sh:677-679); systemd-available guard mirrors the questions feature (install.sh:792) |
| Sub-toggle `amux-gc` enabled by default, probe via `ext_systemd_is_enabled` | met | `feature_amux_gc_probe` install.sh:776-778; default-on implemented as `suboption_amux_gc_default` → `true` (install.sh:1532-1535), consulted by `_selector_init` (install.sh:4294-4302), `_compute_plan_manifest_replay` (install.sh:3748-3753) and `_install_amux_gc_units`' own fallback chain (install.sh:824-848); recorded-false keeps it off (`test_a_recorded_false_keeps_the_timer_off`); `--all` without a manifest → unset state → default on; `--all --yes` replay → manifest-or-default |
| `feature_amux_writes` lists the units; uninstall disables + removes them | met | install.sh:544; `feature_amux_uninstall` install.sh:750-757 (`ext_systemd_disable` — which is `disable --now`, install.sh:2406 — then `rm -f`, then `daemon_reload`); test `test_uninstall_disables_and_removes_the_units` |
| Nothing outside `ext_*` calls systemctl/crontab/loginctl/tmux/ln | met | audited the whole file: every call site lives inside `ext_cron_*` (install.sh:2054-2194), `ext_tmux_*` (2196-2328), `ext_systemd_*` (2330-2425), `ext_symlink_add` (2427); `_install_amux_gc_units` only uses `command -v systemctl` (a check) and `ext_systemd_*` |
| Doc updated (`docs/installer.md`) | met | amux row lists the 2 unit files; the amux writes list gains the units; the sub-toggle table gains `amux-gc` (**on** default); "Five nested opt-ins"; the `--all` line; valid toggle ids |

### Scrutiny items from the brief

- **`EVENT_STOPPED` not in `EVENT_TYPES` — does anything break?** No. `EVENT_TYPES` has no
  validating consumer (definition + comment only, lifecycle_events.py:66-73). The reducers keep
  their own `KNOWN_EVENT_TYPES` and explicitly tolerate unknown types (claude_event_reducer.py:123-159:
  unknown types are collected in `unknown_event_types`, and the `ts` still advances the activity
  clock — exactly what the new comment claims). The driver's turn-end reader matches `"stop"`
  exactly (`_events_of` filters `ev.get("event") == kind`, epic_driver_lib.py:4162), so the
  `"stopped"` marker is never confused with it. The `make_event`/`append_event` `by=` addition is
  backward compatible (default `None`).
- **The generic `suboption_<id>_default` convention.** A manifest-recorded `false` stays off: the
  explicit `. == null` test passes recorded `false` through (never reaches the default) — pinned by
  `test_a_recorded_false_keeps_the_timer_off`, and the decision is enforced twice (the replay loop
  and `_install_amux_gc_units`'s own manifest read, which has the final say). `--all` without a
  manifest leaves the state unset → the install function's default → on, as now documented.
  Selector: probe → manifest → default, and `_apply_selector_to_plan` (install.sh:4610-4613)
  propagates the state the install function then honors. The only untested corner is the replay
  loop's absent→default branch itself — Issue 5.
- **The jq `//` → `. == null` change.** Behavior-preserving for every value the installer actually
  records: recorded `true`/`false` stringify identically; absent now maps to the sub-toggle's
  default instead of hard `false` — the same result for every pre-existing sub-option (all default
  false), and the intended on-default only for `amux-gc`. No other sub-option's behavior changes.
  (The comment "jq's `//` swallows a recorded false" is the reason the naive `'… // default'` form
  is wrong for an on-default toggle; the explicit null test is the correct general shape.)
- **The tightened epic-driver assertion.** Still meaningful: it asserts no `claude-epic-driver` /
  `claude-epic-driver-inhibit` unit was enabled during the feature install, which is §22's contract
  ("enables none of them — that is `epic-driver enable`'s job"). It is weaker than the old
  whole-output ban (a hypothetical enable of, say, `claude-questions-listen` would now slip
  through) — Issue 7 suggests whitelisting `claude-amux-gc` instead of enumerating.

## Issues Found

### Issue 1: [severity: MEDIUM]

- **File:** .claude/hooks/epic_driver_lib.py:6100-6105 (renderer), :6928-6933 (`spawn_next` prior)
- **Problem:** When a dead/retired record has no recorded identity, the no-handle seed still renders
  `- The previous generation's conversation is at None.` followed by "read back what you need from
  that transcript". Not hypothetical: I read the live run's state read-only — **all 28 dead records
  of epic-037** (`~/.local/state/epic-driver/epic-037/state.json`) predate the feature and carry
  neither `transcript_path` nor `session_id`, so the first event to any of them produces exactly this
  seed. The information is genuinely gone (`rm` deleted the handle before this feature existed), but
  telling a fresh session to read `None` is misleading noise on the exact rollout path the task
  names ("This also covers today's 18 hand-removed records").
- **Fix:** In the `ITEM_PRIOR` branch, when `d.get("transcript_path")` is falsy, replace the path
  line (and the "that transcript" clause) with e.g. "no transcript pointer was recorded for the
  previous generation; act on the items below". Optionally the same guard for `from`.

### Issue 2: [severity: LOW]

- **File:** .claude/bin/amux-spawn:3460-3466
- **Problem:** `cmd_stop` appends the `stopped` lifecycle marker for Codex handles too; the
  implementation report claims it is written "only for Claude handles (the lifecycle log is a
  Claude artifact)". Harmless in practice (the reducer tolerates unknown types; gc only reads the
  `ts`), but a Codex stop would create a `.lifecycle.jsonl` where none normally exists, and the
  report misdescribes the code.
- **Fix:** Either gate the append on `not lib.is_codex_handle(handle)` or correct the report/docs.

### Issue 3: [severity: LOW]

- **File:** .claude/bin/amux-spawn:3747
- **Problem:** `oldest = max(f.stat().st_mtime for f in files)` — the variable holds the NEWEST
  mtime (the store's last-activity clock, per D2); the name says the opposite.
- **Fix:** Rename to `last_activity` (and the two f-strings below it).

### Issue 4: [severity: LOW]

- **File:** .claude/hooks/epic_driver_lib.py:6252 and :6264
- **Problem:** `retire_blocked` reads step state with `(state.get("steps") or {}).get(step_id,
  {}).get("status")` and iterates `(s.get("inflight") or {})` over `values()`. The codebase's
  established defensive pattern is `.get(k) or {}` (e.g. epic_driver_lib.py:5842, 5950, 8611); a
  `null` entry in `state.json`'s `steps` would raise AttributeError here instead of degrading.
  Unreachable today (`ensure_step_states` always writes dicts; a tick-level exception is caught as
  `tick_error`), hence LOW, but this is the only new code using the weaker form.
- **Fix:** Use `.get(step_id) or {}` and skip non-dict values in the `any()`.

### Issue 5: [severity: LOW]

- **File:** tests/test_unit_installer.py (TestAmuxGcFeature); install.sh:3748-3753
- **Problem:** Test gap, found by mutation: reverting `_compute_plan_manifest_replay`'s sub-toggle
  jq back to `'… // false'` (which would leave the timer OFF for a manifest that predates
  `amux-gc` on a `--yes` replay — a plausible rollout path on this workstation) keeps the whole
  installer suite green. The recorded-false contract is pinned only through `_install_amux_gc_units`'s
  own manifest read; the replay loop's and `_selector_init`'s absent→default branches are untested.
  The shipped code is correct (verified by reading); only the pin is missing.
- **Fix:** One test: write a manifest without an `amux-gc` key, run `run_installer(home, ["--yes"])`
  (no selection → true replay mode), assert the enable seam was asked for `claude-amux-gc.timer`.

### Issue 6: [severity: LOW]

- **File:** tests/test_unit_epic_driver.py (TestRetire)
- **Problem:** No dedicated blocker case for `pane_in_mode` — `retire_blocked` blocks on it and on
  unknown mode (epic_driver_lib.py:6262), but the "each condition on its own" test covers only
  driver/step/busy/attached/attachment-unknown/inflight/outbox/queued/rotation/warm. (The task's
  own test list omits it too, so this is a gap against the implementation, not the task text.)
- **Fix:** Add a `display={"pane_in_mode": "1", …}` variant to `_blocked`.

### Issue 7: [severity: LOW]

- **File:** tests/test_unit_installer.py:5398-5405
- **Problem:** The tightened assertion enumerates the two epic-driver units rather than
  whitelisting the one legitimately-enabled unit; a future default-on sub-toggle elsewhere would
  silently widen it again.
- **Fix:** Assert every `ext_systemd_enable` line names `claude-amux-gc.timer` (the sole permitted
  enable in that run).

## Code Quality Notes

- **The retire pass is a faithful clone of the reap pattern** (COMMIT `retiring_at` → effect →
  COMMIT result/failure), which is what invariant 5 demands; the failure path mirrors `reap_error`
  (no alarm, retried next tick), and the test asserts both the recorded error and the successful
  retry.
- **`cmd_stop` is properly defensive**: handle re-read under `SpawnLock` (resume's pattern), the
  refusal list identical to `rm`'s (`running/stuck/spawning`), `amux stop` fail-soft with a
  `tmux_kill_session` fallback and a final survival check, marker written only after the session is
  really gone, and a derived-terminated no-op deliberately writes no marker (it would advance gc's
  activity clock for a no-op — a nice detail).
- **gc is conservative in the right directions**: unknown activity ⇒ keep; unknown attachment ⇒ do
  not report; the orphan scan uses the pre-run handle set, so one run never cascades into a
  just-removed handle's log; `--registrations` is a hard gate in front of `amux rm`.
- **Test quality is genuinely good**: 35 new tests (count verified in the diff), all against the
  real code — the stop/resume/gc tests drive the real CLI over the fake amux env; the driver tests
  run full ticks. Four mutations were applied and reverted per the cp-backup protocol; three were
  caught immediately (attachment blocker, the `--registrations` gate, the running-refusal), the
  fourth exposed Issue 5's gap. All files were restored byte-identical (sha256-verified) before the
  final suite run.
- **Small nits**: `oldest = max(...)` (Issue 3); `_lifecycle_last_epoch` imports `datetime` inside
  the function (mirrors `_iso_epoch`'s existing local import, so consistent with the file's style);
  `docs/amux-spawn-agent-reference.md` does not mention `stop`/`gc` yet — not in the task's file
  list, but it is the surface people read, so it will drift (Note 10).
- **Rollout is not done, by design**: everything reviewed is working-tree only; the installed
  driver still runs `dcaa9d5-dirty`. Per the task's rollout section (and constraint 1),
  `./install.sh` between ticks and the first `amux-spawn gc --dry-run` are the operator's steps.
  This review makes no claim about the "Done when" items that require the install + live ticks
  (037 retiring within a tick of an hour's quiet, `systemctl --user list-timers` showing
  `claude-amux-gc.timer`).

## Suite results (run by this reviewer, `CLAUDE_INSTALL_NO_EXTERNAL=1`, foreground)

| Suite | Result |
|---|---|
| `--module unit_epic_driver` | Ran 596 tests — OK |
| `--module unit_amux_rm` | Ran 39 tests — OK |
| `--module unit_amux_resume` | Ran 68 tests — OK (37.6 s; real CLI over the fake amux env) |
| `--module unit_installer` | Ran 230 tests — OK (177 s; 205 s under the mutation run) |
| `unit_lifecycle_events`, `unit_claude_reducer`, `unit_amux_spawn`, `unit_amux_reads`, `unit_spawn_producer` | all OK (`unit_amux_reads`: 1 skip) |
| Full suite (first run, clean tree) | exit 0 |
| **Full suite (final run, after mutation restore)** | **Ran 3444 tests in 549.735s — OK (skipped=2), exit 0 — exactly the expected baseline; no count drop** |
| Compile / import | `py_compile` clean on all 8 changed Python files; `bash -n install.sh` clean; `epic_driver_lib`, `lifecycle_events` and the amux-spawn CLI all import cleanly (`EVENT_STOPPED in EVENT_TYPES == False`, as designed) |
| Mutations (cp-backup protocol, sha256-verified restore) | driver ignores attachment → FAILED (2); gc drops the `--registrations` gate → FAILED (1); stop drops the running-refusal → FAILED (1); installer replay jq back to `// false` → OK (the gap of Issue 5) |

The only working-tree writes after the final suite run were this report file (gitignored
`agents_output/`); all code files were sha256-verified identical to the pre-mutation snapshot
before that run.

## Final git-status gate

```
 M .claude/bin/amux-spawn
 M .claude/hooks/epic_driver_lib.py
 M .claude/hooks/lifecycle_events.py
 M architecture.md
 M docs/improvement-opportunities.md
 M docs/installer.md
 M install.sh
 M tasks/50_epic_driver/50-12-evidence-reconstructed.md
 M tests/fake_amux_env.py
 M tests/run_all_tests.py
 M tests/test_unit_amux_resume.py
 M tests/test_unit_amux_rm.py
 M tests/test_unit_epic_driver.py
 M tests/test_unit_installer.py
?? .claude/bin/cache-probe
?? .claude/hooks/cache_probe_lib.py
?? docs/cache-probe.md
?? plugins/agent-rows/tsconfig.json
?? tests/fixtures/cache-probe/
?? tests/test_unit_cache_probe.py
```

Exactly the 10 in-scope task-58 files plus the 10 known out-of-scope files from the session-start
snapshot — nothing missing, nothing unexpectedly clean, no destroyed work. (This report itself is
under the gitignored `agents_output/` and does not appear.)

## Questions for User

1. **C.3 stays wired ON?** The task's store-3 text says "The operator confirms or strikes this at
   review." The implementation ships `--registrations` inside the timer's ExecStart (striking it
   later is a one-line unit edit). The review brief lists that exact ExecStart as required, so I
   treated it as decided — please confirm the daily pruning of plain interactive-session
   registrations (~1372 candidates on the first run) is wanted before the timer's first real pass.
2. Issue 1 (the `at None` seed for the legacy 037 records): fix in this task, or accept the noise
   for records whose pointer is already lost?
