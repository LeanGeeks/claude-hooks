# Implementation Report — Task 59: pending timers in the status line

## Summary

New hook `.claude/hooks/timers_hook.py` mirrors `CronCreate` jobs and the `/loop`
`ScheduleWakeup` into one JSON file per session under `~/.claude/timers/` (fcntl lock,
atomic writes, fail-open), including the `/clear` park/adopt protocol from the O2
findings. `statusline.py` gained `format_timers_segment()` — a stdlib-only, fully
exception-isolated `⏰` segment placed between the cache cell and the quota segments,
with fired-timer detection from the transcript tail, in-memory pruning, and a
day-stepping Vixie cron matcher. `install.sh` ships the hook with the statusline
feature (module list, `MODULE_OWNERS`, `REQUIRED_HOOKS`, three guarded hook entries,
probe, uninstall, timers dir), and the task file records F7–F10 with the rewritten
events-table rows (Rev 3).

## Files Created

- `.claude/hooks/timers_hook.py` — the mirror hook (stdin JSON → `hook_event_name`
  dispatch; no CLI flags; `CLAUDE_TIMERS_STATE_DIR` override; debug log only with
  `CLAUDE_HOOK_DEBUG=1`).
- `tests/test_unit_timers_hook.py` — 36 tests, F2/O1–O3 payload shapes verbatim.
- `.claude/statusline/test_timers.py` — 37 standalone tests (pattern of
  `test_cache_freshness.py`).

## Files Modified

- `.claude/statusline/statusline.py` — timers section (helpers + matcher +
  `format_timers_segment`, whole body in `try/except Exception: return []`) and the
  one-line wiring in `render_status_line` after `*format_cache_segment`, before
  `*quota_segments`. Stdlib-only imports unchanged.
- `install.sh` — `feature_statusline_modules()` → `timers_hook.py`; probe requires the
  module + a PostToolUse command containing it; install copies the module, creates
  `~/.claude/timers/`, wires `PostToolUse[CronCreate|CronDelete|CronList|ScheduleWakeup]`,
  `SessionStart[*]`, `SessionEnd[*]` in guarded form; uninstall drops the entries
  (by script path), the module (refcounted via `MODULE_OWNERS`) and the dir;
  `REQUIRED_HOOKS` + `MODULE_OWNERS[timers_hook.py]="statusline"`.
- `tests/test_unit_installer.py` — `TestTimersHookWiring` (8 tests).
- `tests/run_all_tests.py` — `unit_timers_hook` module key +
  `CLAUDE_TIMERS_STATE_DIR` isolation override (same `setdefault` convention as
  `CLAUDE_LIMITS_STATE_DIR`), so no suite test reads/writes the real `~/.claude/timers/`.
- `.claude/statusline/README.md` — timers segment section, three sample-output rows,
  `test_timers.py` in the test list.
- `docs/installer.md` — statusline "what each feature writes" gains the hook module,
  the three entries, the probe change and the uninstall behaviour.
- `tasks/59_timers_in_statusline.md` — Rev 3 (see Spec deltas).

## Verification

Compile/syntax: `python3 -m py_compile` on every changed/new Python file — PASS;
`bash -n install.sh` — PASS; `statusline.py` imports stdlib only (datetime, hashlib,
json, os, re, socket, sys, tempfile, time, urllib, dataclasses, typing).

Commands and results (`timeout 600000`, foreground, logs under /tmp):

| Command | Result |
|---|---|
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_timers_hook` | Ran 36 tests — OK |
| `… --module unit_installer` | Ran 239 tests — OK (339 s) |
| `… --module unit_keep_awake` | Ran 34 tests — OK |
| `… --module unit_epic_driver` | Ran 597 tests — OK |
| `… --module unit_measurement_helpers` | Ran 31 tests — OK |
| `… --module plugin_agent_rows` | Ran 10 tests — OK |
| `… --module unit_python_compat` | Ran 15 tests — OK (skipped=1, pre-existing) |
| `… --module installer_agent_rows` | Ran 17 tests — OK |
| `… --module installer_limits` | Ran 14 tests — OK |
| `… --module installer_migration` | Ran 14 tests — OK |
| `… --module unit_lifecycle_events` | Ran 17 tests — OK |
| `python3 .claude/statusline/test_timers.py -v` | Ran 37 tests — OK |
| `python3 .claude/statusline/test_cost_engine.py` | Ran 10 — OK |
| `… test_deepseek_pricing.py` | Ran 12 — OK |
| `… test_additional_vendor_pricing.py` | Ran 17 — OK |
| `… test_hardening.py` | Ran 15 — OK |
| `… test_glm_quota.py` | Ran 40 — OK |
| `… test_subagent.py` | Ran 35 — OK |
| `… test_cache_freshness.py` | Ran 50 — OK |

The manager-measured baseline on the untouched tree is 3617 tests OK, 2 skipped;
this change adds 44 suite tests (+36 `unit_timers_hook`, +8 installer), so the full
suite should report ~3661 OK with the same 2 skips. The full-suite run is the
manager's final gate (13–22 min, background).

**Hook timing** (installed form `[ -f <script> ] || exit 0; python3 <script>`,
representative `CronCreate` payload, n=25): min 94.2 ms, **median 125.7 ms**,
p90 134.9 ms, max 147.0 ms. Breakdown on this workstation: bare `python3 -c pass`
median 53–55 ms (the floor for any hook the installer wires this way),
`import json,hashlib,fcntl` brings it to 94.5 ms, hook body ≈ 12 ms, lock+read+write
≈ 19 ms. The shipped `keep_awake_hook.py` measures ~194 ms no-op on the same machine
in the same session. I trimmed every avoidable import (no `tempfile`/`pathlib`/
`typing` — together ~60 ms); what remains is interpreter + `json`/`hashlib` import
cost. See Blockers for the 50 ms target.

Installed: not applicable — rollout is deferred to the manager.

### Tests added (name → the spec bullet it proves)

`tests/test_unit_timers_hook.py` (36):

| Test | Proves |
|---|---|
| TestCronCreate.test_one_shot_is_mirrored_with_verbatim_fields | §A CronCreate row on the F2 one-shot payload (label, expires null, next_fire_at ms→s) |
| TestCronCreate.test_recurring_expiry_comes_from_max_age_ms | expires_at = created_at + maxAgeMs/1000 |
| TestCronCreate.test_float_next_fire_at_is_accepted | F10 float epoch-ms accepted |
| TestCronCreate.test_recurring_without_times_gets_seven_day_expiry | older builds: no nextFireAt/maxAgeMs → +7 d |
| TestCronCreate.test_label_is_the_first_prompt_line_capped_at_60 | label rule (first line, ≤60) |
| TestCronCreate.test_recreate_with_same_id_replaces_and_resets_created_at | add-or-replace by id |
| TestCronDelete.test_delete_removes_the_job | §A CronDelete row |
| TestCronDelete.test_delete_of_unknown_id_is_a_noop | robustness of delete |
| TestCronListReconcile.test_reconcile_drops_vanished_jobs_and_keeps_created_at | reconcile = exactly returned jobs; created_at/expires_at kept; next_fire_at refreshed |
| TestCronListReconcile.test_reconcile_adds_missing_jobs | adds missing; missing recurring → false; new created_at |
| TestCronListReconcile.test_reconcile_new_recurring_job_gets_seven_day_expiry | expires rule for new ids |
| TestCronListReconcile.test_reconcile_does_not_add_the_wakeups_own_job | F8: wakeup's own CronList job not double-counted |
| TestCronListReconcile.test_reconcile_keeps_a_user_job_created_for_the_same_minute | F8: same-minute user job kept (known by id) |
| TestCronListReconcile.test_reconcile_with_no_pending_wakeup_adds_every_job | guard inert without a pending wakeup |
| TestScheduleWakeup.test_wakeup_uses_scheduled_for_not_now_plus_delay | F10: fire_at = scheduledFor (minute-rounded), not now+delay |
| TestScheduleWakeup.test_second_wakeup_replaces_the_first | F7/O1: single wakeup object, replaced |
| TestScheduleWakeup.test_stop_true_clears_the_wakeup | stop: true → null |
| TestScheduleWakeup.test_wakeup_label_is_first_line_of_reason | wakeup label rule |
| TestSessionLifecycle.test_startup_drops_session_only_timers | SessionStart startup drops non-durable + wakeup |
| TestSessionLifecycle.test_resume_drops_session_only_timers | same for resume |
| TestSessionLifecycle.test_compact_keeps_everything | compact changes nothing |
| TestSessionLifecycle.test_session_end_deletes_the_mirror | SessionEnd prompt_input_exit/other delete |
| TestSessionLifecycle.test_session_end_clear_renames_to_pending_clear | park to pending-clear-<cwd hash>.json with timestamp |
| TestSessionLifecycle.test_session_end_clear_without_a_mirror_creates_nothing | park with no mirror is a no-op |
| TestClearAdopt.test_clear_adopts_crons_and_wakeup_under_the_new_id | adopt under the new session key; crons AND wakeup carried (O2b); park consumed |
| TestClearAdopt.test_adoption_is_refused_after_the_30s_window | stale park never adopted |
| TestClearAdopt.test_adoption_is_refused_for_another_cwd | same-cwd rule |
| TestClearAdopt.test_a_fresh_pending_clear_wins_over_a_second_clear_same_cwd | double-clear weak-spot decision (I2) |
| TestSweep.test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock | 30-day sweep; .lock never deleted |
| TestSweep.test_sweep_survives_an_unwritable_directory | sweep never breaks the hook |
| TestRobustness.test_a_corrupt_mirror_is_rewritten_not_fatal | corrupt mirror rewritten, exit 0 |
| TestRobustness.test_unknown_tool_leaves_the_mirror_alone | unknown tool no-op |
| TestRobustness.test_malformed_stdin_exits_zero_silently | fail open, no stdout |
| TestRobustness.test_debug_log_only_with_claude_hook_debug | debug log gated on the env flag |
| TestRobustness.test_a_subagent_call_lands_in_the_parents_mirror | F9/O3: agent_id ignored, parent mirror |
| TestRobustness.test_concurrent_writers_serialize_under_the_lock | concurrent writers → valid JSON, no lost updates |

`.claude/statusline/test_timers.py` (37):

| Test | Proves |
|---|---|
| MirrorReadingTest.test_no_file/corrupt_file/wrong_version_mean_no_segment | §B1 |
| MirrorReadingTest.test_missing_session_id_means_no_segment | §B1 guard |
| MirrorReadingTest.test_float_next_fire_at_is_read_as_seconds | F10 float seconds in the mirror |
| RenderingTest.test_one_timer_shows_time_and_truncated_label | §B5 one timer, 24-char label |
| RenderingTest.test_several_timers_show_the_count_and_the_soonest | §B5 several: count + soonest |
| RenderingTest.test_an_overdue_timer_shows_due | §B5 overdue → due |
| RenderingTest.test_due_sorts_before_future_timers | §B5 due first |
| RenderingTest.test_an_overdue_timer_is_dropped_after_six_hours / stays_due_inside_six_hours | §B3 6 h boundary both ways |
| RenderingTest.test_a_time_beyond_24h_renders_as_a_date | §B5 date format |
| RenderingTest.test_a_wakeup_counts_as_a_timer_with_its_reason_as_label | §B5 wakeup rule |
| RenderingTest.test_the_label_is_truncated_to_24_chars_with_an_ellipsis | truncation unit-tested |
| FiredDetectionTest.test_a_fired_one_shot_is_dropped_by_scheduled_task_id | §B2/F3 |
| FiredDetectionTest.test_a_fired_wakeup_is_dropped_by_loop_wakeup_and_time | §B2/F3 (≥ fire_at−5 s and ≥ set_at) |
| FiredDetectionTest.test_an_older_loop_wakeup_firing_does_not_clear_a_newer_wakeup | firing older than set_at doesn't count |
| FiredDetectionTest.test_a_loop_wakeup_firing_more_than_five_seconds_early_is_not_the_fire | the −5 s slack |
| FiredDetectionTest.test_no_transcript_path_still_renders_the_timers | no transcript → no fired detection, still renders |
| RecurringTest.test_next_fire_at_in_the_future_wins_over_the_cron_expression | §B4 |
| RecurringTest.test_next_fire_recomputes_from_the_cron_across_midnight | §B4 recompute, midnight |
| RecurringTest.test_next_fire_recomputes_across_month_end | §B4 month end |
| RecurringTest.test_day_of_month_and_day_of_week_are_ored | §B4 Vixie OR semantics (independent oracle) |
| RecurringTest.test_an_expired_recurring_job_is_dropped | §B3 expires_at |
| RecurringTest.test_an_unparseable_cron_falls_back_to_the_human_schedule | §B4 fallback |
| RecurringTest.test_a_cron_that_matches_nothing_within_the_horizon_falls_back | §B4 fallback + day-skip cost (<0.25 s, measured) |
| RecurringTest.test_a_one_shot_without_next_fire_at_falls_back_to_human | fallback for missing time |
| CronMatcherTest.test_field_syntax | `*`, lists, ranges, `*/n`, `a-b/n`, range errors |
| CronMatcherTest.test_expressions_with_wrong_shape_do_not_parse | 4/6 fields, names, @macros, out-of-range |
| CronMatcherTest.test_friday_noon_matches_the_next_friday / sunday_is_dow_zero | cron dow numbering (Sunday=0) |
| CronMatcherTest.test_the_horizon_caps_the_search | min(expires_at, now+31 d) cap |
| SegmentPlacementTest.test_the_segment_sits_between_cache_and_quota | §B6 placement |
| SegmentPlacementTest.test_nothing_pending_leaves_no_segment | §B5 no segment when empty |
| SegmentPlacementTest.test_an_exception_inside_the_segment_leaves_the_line_intact | §B fail-open of the segment |
| EndToEndTest.test_the_segment_reaches_stdout | whole-script render with a mirror |
| EndToEndTest.test_a_garbage_mirror_does_not_break_the_line | end-to-end fail-open |

`tests/test_unit_installer.py` → TestTimersHookWiring (8):

| Test | Proves |
|---|---|
| test_module_dir_and_entries_are_installed_in_guarded_form | §C: module copied, dir created, three entries, exact guarded command |
| test_guarded_command_tolerates_a_removed_script | §C: the guard actually protects a live session |
| test_probe_passes_after_install | §C probe happy path |
| test_probe_fails_when_the_module_is_missing | §C probe: module required |
| test_probe_fails_when_the_posttooluse_wiring_is_missing | §C probe: wiring required (pre-59 installs show stale) |
| test_uninstall_removes_entries_module_and_dir | §C uninstall |
| test_reinstall_does_not_duplicate_entries | idempotent wiring |
| test_timers_entries_coexist_with_keep_awake_and_amux | per-script ownership on shared SessionEnd |

## Mutation proofs

Each: break, named test red, restore (cp backup), green again.

| # | Broken | Test that went red |
|---|---|---|
| M1 | reconcile resets `created_at` for known ids | test_reconcile_drops_vanished_jobs_and_keeps_created_at |
| M2 | reconcile re-appends vanished jobs | test_reconcile_drops_vanished_jobs_and_keeps_created_at |
| M3 | `SessionEnd clear` deletes instead of parking | test_clear_adopts_crons_and_wakeup_under_the_new_id + test_session_end_clear_renames_to_pending_clear |
| M4 | adoption ignores the 30 s window | test_adoption_is_refused_after_the_30s_window |
| M5 | pending file keyed by a fixed name (cwd check gone) | test_adoption_is_refused_for_another_cwd |
| M6 | wakeup-own-job guard returns False | test_reconcile_does_not_add_the_wakeups_own_job |
| M7 | fired-id collection disabled | test_a_fired_one_shot_is_dropped_by_scheduled_task_id |
| M8 | wakeup-fired detection disabled | test_a_fired_wakeup_is_dropped_by_loop_wakeup_and_time |
| M9 | 6 h overdue drop disabled (1e9 s) | test_an_overdue_timer_is_dropped_after_six_hours |
| M10 | overdue renders `later` instead of `due` | test_an_overdue_timer_shows_due |
| M11 | dom/dow ANDed instead of ORed | test_day_of_month_and_day_of_week_are_ored |
| M12 | segment `except` re-raises | test_an_exception_inside_the_segment_leaves_the_line_intact |
| M13 | guarded command → plain `python3` | test_module_dir_and_entries_are_installed_in_guarded_form + test_guarded_command_tolerates_a_removed_script |
| M14 | probe drops the timers_hook checks | test_probe_fails_when_the_module_is_missing + test_probe_fails_when_the_posttooluse_wiring_is_missing |

M1 also caught a lesson: the first attempt at M2 silently patched the CronCreate
branch (identical trailing context) and stayed green; redone against the CronList
branch it failed as required. Every mutation was restored via `cp` of a pre-made
backup (never `git checkout`), and all suites re-ran green afterwards.

## Decisions

Recorded in the task file as I1–I5; plus these implementation choices:

- **Day-stepping cron search** instead of literal minute-by-minute: candidate days
  are checked first (pure date arithmetic), datetimes are built only for allowed
  hour×minute pairs, so a never-matching cron costs ~31 day checks (<1 ms measured,
  test asserts <0.25 s) — satisfies the brief's "skip whole days cheaply".
- **Import diet in the hook**: no `tempfile` (pulls `shutil`), `pathlib`, or
  `typing` — ~60 ms of interpreter time on this machine; the temp file is
  `<name>.tmp<pid>.<monotonic_ns>` + `os.replace`, same atomicity, same pattern
  class as keep-awake's writer.
- **Sweep also collects abandoned `.json.tmp*` files** (a crashed writer's litter),
  still never `.lock`.
- **Render details the spec left open**: several timers with the first one due →
  `⏰ N · due "…"`; several with a no-time fallback first → `⏰ N · "human"`;
  month names are a fixed English table (locale-independent `%b`).
- **`python3 -S` would shave ~15 ms** but deviates from the repo's established
  hook command form; not done.

Known limitations (also in the task file where relevant):

- **50 ms target unattainable here** (see Blockers).
- **Double `/clear` in one cwd within the adopt window**: the second session's
  mirror is dropped (first park wins) — missing data beats wrong data (I2). The
  real window is ~250 ms because the adopter lands that fast.
- **CronList guard false positive**: a user job never mirrored (created before the
  hook existed) whose `nextFireAt` coincides with the pending wakeup's minute would
  be hidden from `crons`. Display-only, narrower than "same minute" (needs
  millisecond-equal `nextFireAt`), self-heals when the job is created/seen again.

## Spec deltas (task-file rows rewritten from the O1–O3 facts)

- §Facts: new F7 (O1 replace), F8 (O2/O2b survive-under-new-id + wakeup-is-a-cron +
  reason/source values), F9 (O3 subagents), F10 (float ms, minute-rounded
  `scheduledFor`), each citing `agents_output/59_open_questions_report.md`.
- Events table: "SessionStart clear or compact → Nothing (see O2)" split into the
  **clear adopt** row (30 s, same cwd, crons AND wakeup carried) and a compact row;
  "SessionEnd → delete unless clear" split into the **clear park** row (with the
  fresh-park-wins rule) and an other-reasons row; CronList row gained the
  wakeup-own-job exclusion and float `nextFireAt`; ScheduleWakeup row gained
  "scheduledFor verbatim, never now + delay" and the F7 pointer.
- §Open questions replaced by resolved pointers to F7–F9.
- §B "Subagents" note updated from "unverified (O3)" to the F9 fact.
- §Tests bullets updated for the adopt cases; new §Implementation decisions I1–I5;
  Rev 3 header note; Status → "implemented 2026-12-11, awaiting review".

## Blockers

- **The <50 ms hook target cannot be met on this workstation by any `python3`
  hook.** Requirement (task §A): "The target is under 50 ms." Measured: bare
  `python3 -c pass` = 53–55 ms median here (n=25), i.e. the interpreter alone
  exceeds the target before any hook code runs; `import json` (required to read
  stdin) adds ~31 ms. The hook as shipped measures **125.7 ms median** (94 ms min)
  in the installed form — leaner than the already-shipped `keep_awake_hook.py`
  (~194 ms no-op on the same machine), with every avoidable import removed. What
  would resolve it: accept the measured number as this machine's floor (the number
  that matters is the delta over a trivial hook, ≈30 ms), or re-spec the target for
  an idle machine. Not fixable from inside the task.
- Live end-to-end verification (§Rollout) was not run — per the brief, installing on
  this workstation is deferred to the manager, so the rollout checklist (one-shot
  appears/disappears, recurring next-fire, wakeup in `/loop`, restart clears)
  remains for the manager after `./install.sh`.

## Questions for User

None.
