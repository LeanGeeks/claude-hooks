# Fix Report — Task 58 review follow-up (Issues 1-7, Note 10)

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

All seven review issues were valid on inspection and were fixed as specified; Note 10's doc
touch-up is done. No issue turned out to be wrong. Everything below is in the uncommitted
working tree (git is untouched: no commits, no checkout, no stash).

## Issue 1 (MEDIUM) — the no-handle seed rendered "conversation is at None"

- **Changed** `.claude/hooks/epic_driver_lib.py:6099-6116` (`_item_lines`, `ITEM_PRIOR` branch).
  When `transcript_path` is falsy the renderer no longer prints "The previous generation's
  conversation is at None." nor the "read back what you need from that transcript" clause. It
  prints instead "- No transcript pointer was recorded for the previous generation (...); act on
  the items below.", folding in "- (its Claude session id is <sid>)" when a `session_id` exists,
  else "- (neither a transcript path nor a session id was recorded)". The pointer line, the
  session-id line and the "that transcript" clause now render only when a transcript path exists.
  The `from` header is guarded the same way: `d.get('from') or '?'` (`?` is the fallback the
  codebase already uses, e.g. gc's `{workspace or '?'}`). `from` is `rec.get("name")` and is
  defensively unreachable as None, but it is guarded as the brief directed.
- **Test added** `tests/test_unit_epic_driver.py:5129`
  `test_a_record_with_no_recorded_identity_names_no_none_transcript` (sibling of the existing
  no-handle test, in `TestRetire`): a dead record whose `session_id`/`transcript_path` are popped
  spawns g2 with a seed that contains no `"None"`, contains the no-pointer wording, and says
  "act on the items below".
- One wording note: the seed's sentence-case is "No transcript pointer was recorded…" (it starts
  a bullet line), so the test asserts that exact casing.

## Issue 2 (LOW) — `cmd_stop` wrote the `stopped` marker for Codex handles

- **Changed** `.claude/bin/amux-spawn:3462`: the lifecycle append is now gated on
  `lifecycle_events is not None and not lib.is_codex_handle(handle)` (the file's existing helper,
  `amux_spawn_lib.is_codex_handle`), with a comment naming the reason (the lifecycle log is a
  Claude artifact; the reducer and gc read it). The docstring (:3406-3410) was corrected to match
  — it previously implied the marker is always written.
- **Test added** `tests/test_unit_amux_rm.py:661` `test_stop_writes_no_lifecycle_marker_for_a_codex_handle`
  (in `TestStop`): seeds a `provider="codex"` handle whose artifact ends in `turn.failed` (so the
  derived state is `terminated`, which passes the running/stuck/spawning refusal and drives the
  stop all the way through the marker's write path with the tmux session alive), runs the real
  `cmd_stop`, and asserts exit 0, the handle kept, and **no** `cx-1.lifecycle.jsonl`.

## Issue 3 (LOW) — misleading `oldest` name in gc's registration store

- **Changed** `.claude/bin/amux-spawn:3751-3762`: `oldest = max(...)` renamed to `last_activity`
  (it holds the NEWEST mtime — the store's last-activity clock per D2), including both f-strings
  that format it. No behavior change.

## Issue 4 (LOW) — weak `.get(step_id, {})` in `retire_blocked`

- **Changed** `.claude/hooks/epic_driver_lib.py:6262`: step state is now read with the codebase's
  defensive `((state.get("steps") or {}).get(step_id) or {}).get("status")` (same shape as
  :5842/:5950/:8611), so a `null` step entry degrades instead of raising AttributeError.
- **Changed** `.claude/hooks/epic_driver_lib.py:6274-6275`: the inflight `any()` skips non-dict
  step values via `isinstance(s, dict) and ...` (the established guard style, cf. :3142, :4162).

## Issue 5 (LOW) — untested replay-loop absent→default branch

- **Test added** `tests/test_unit_installer.py:5601`
  `test_a_manifest_without_the_key_replays_the_timer_on` (in `TestAmuxGcFeature`): installs amux,
  deletes `features.amux.options["amux-gc"]` from the manifest, runs `run_installer(home, ["--yes"])`
  (no selection → true `_compute_plan_manifest_replay` mode, not the `--only` path the
  recorded-false test exercises), and asserts the `ext_systemd_enable` seam was asked for
  `claude-amux-gc.timer` and the option is recorded back as `True`. This is the mutation the
  reviewer ran (jq back to `// false`) failing: with it, this test goes red.

## Issue 6 (LOW) — no dedicated `pane_in_mode` blocker case

- **Changed** `tests/test_unit_epic_driver.py:5019-5022` (`TestRetire._blocked`): two new cases —
  "pane in a mode" (`dict(IDLE_DISPLAY, pane_in_mode="1")`) and "pane mode unknown"
  (`pane_in_mode=""`, which the reading maps to `None`), both added to the condition tuple at
  :5048-5049. Both block the retire on their own while the session stays `live` and no stop runs.
  The helper made the unknown-mode variant one line, so both variants were added.

## Issue 7 (LOW) — the tightened epic-driver enable assertion

- **Changed** `tests/test_unit_installer.py:5401-5404`
  (`TestEpicDriverFeature.test_on_places_every_file_and_the_three_units_and_enables_none`): the
  two per-unit `assertEqual(..., [], enables)` checks are replaced by a whitelist — every
  `ext_systemd_enable` line in the run must name `claude-amux-gc.timer` (the sole permitted
  enable, from the promoted amux prerequisite). A future default-on sub-toggle elsewhere now
  fails this test instead of slipping through.

## Note 10 — docs drift

- **Changed** `docs/amux-spawn-agent-reference.md:163-173`: the "Listing and tearing down"
  surface block gains `amux-spawn stop <name>` (stop the session, keep the handle — `resume`
  restarts the same conversation) and `amux-spawn gc --dry-run` (prunes stopped handles, orphan
  lifecycle logs and plain registrations idle past 14d by default; never a session with a tmux
  session, never a handle an enabled epic-driver run lists as live/spawning/resuming), in the
  doc's `command  # comment` style. The Key-flags `--force` row (:205) now lists `rm`, `stop`.

## Verification

Environment: `CLAUDE_INSTALL_NO_EXTERNAL=1`, all runner invocations foreground; install.sh never
run; nothing under `~/.claude`, `~/.local`, `~/.config` written (epic-037 untouched; the review
question about its live state was not re-opened).

Quick iteration ran the touched classes directly with the runner's env guards replicated
(`TestRetire` 11 OK incl. the new test + 2 blocker subTests; `TestStop` 8 OK incl. the new Codex
test; `TestAmuxGcFeature` 7 OK incl. the new replay test; the whitelist test 1 OK).

Required module runs (`python3 tests/run_all_tests.py --module …`):

| Module | Result |
|---|---|
| `unit_epic_driver` | Ran 597 tests — OK (baseline 596 + 1 new) |
| `unit_amux_rm` | Ran 40 tests — OK (baseline 39 + 1 new) |
| `unit_installer` | Ran 231 tests — OK, 178 s (baseline 230 + 1 new) |
| `unit_amux_resume` | Ran 68 tests — OK, 37 s (amux-spawn changed; no resume path touched) |

**Full suite:** `Ran 3447 tests in 512.090s — OK (skipped=2)`, exit 0 — exactly the 3444 baseline
plus the 3 new tests; **no count drop**. (First full-suite run also exited 0, but a straggler test
subprocess prints after unittest's summary and a `| tail -6` hid the count line, so the suite was
rerun once with full output captured to confirm the number.)

Static checks: `python3 -m py_compile` clean on all 5 changed Python files. `install.sh` untouched,
so no `bash -n` was required (and per constraint 1 install.sh was never executed in any mode).

**Final git status gate:** the dirty set is exactly the 10 in-scope task-58 files from the review
(.claude/bin/amux-spawn, .claude/hooks/epic_driver_lib.py, .claude/hooks/lifecycle_events.py,
docs/installer.md, install.sh, tasks/50_epic_driver/50-12-evidence-reconstructed.md,
tests/fake_amux_env.py, tests/run_all_tests.py, tests/test_unit_amux_resume.py,
tests/test_unit_amux_rm.py, tests/test_unit_epic_driver.py, tests/test_unit_installer.py — the
review's list) **plus `docs/amux-spawn-agent-reference.md`**, which this fix pass deliberately
introduced for Note 10 (it was clean at review time because the review made no doc change), plus
the 10 known out-of-scope files. Nothing else modified, nothing unexpectedly clean.

## Residual concerns

- None blocking. Two observations for the record: (1) the `'?'` fallback for a `from`-less prior
  header is defensive-only — records always carry a `name` today; (2) the review's Question 1
  (C.3 `--registrations` wired ON in the timer's ExecStart) and Question 2 (Issue 1) remain for
  the operator — Issue 2 of that list is now moot (fixed here), C.3 is untouched per the brief
  (the review's own ExecStart pin requires it).
- Rollout remains the operator's steps, as the review already noted: `./install.sh` between ticks,
  then the first `amux-spawn gc --dry-run`.
