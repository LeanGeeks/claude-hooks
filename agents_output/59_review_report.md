# Review Report - Task 59: pending timers (CronCreate / ScheduleWakeup) in the status line

Reviewed 2026-12-11 against `tasks/59_timers_in_statusline.md` Rev 3 and
`agents_output/59_open_questions_report.md`. All evidence below was re-derived from the
code, not taken from the implementation report. The work is uncommitted; the diff was
read via `git diff HEAD -- <tracked files>` plus full reads of the three new files.

## Verdict: PASS

No BLOCKER, no HIGH. 3 MEDIUM, 7 LOW. Everything the task file requires is implemented,
wired and tested; the MEDIUMs are edge-case behaviour and one installer probe weakness.

## Completeness Check

### §A Hook (`timers_hook.py`)

| Requirement | Status | Evidence |
|---|---|---|
| Mirror per session, key = sha256(session_id)[:16], helper duplicated not imported | met | `.claude/hooks/timers_hook.py:77-93` (comment at 79-81 says why) |
| Schema v1 / session_id / updated_at / crons / wakeup; epoch seconds | met | 136-138 (`empty_mirror`), `_epoch_seconds` ms→s at 109-116; tests assert fields |
| Atomic write (temp + `os.replace`) | met | 153-167 |
| `fcntl` lock on `<dir>/.lock` | met, with caveat | 177-189 — blocking `LOCK_EX`, no timeout (Issue 3) |
| PostToolUse CronCreate: add/replace by id, label = first line ≤ 60, created_at = now, expires from maxAgeMs / +7 d recurring / null one-shot, recurring from response → input → false | met | 196-223; tests `TestCronCreate` (6) |
| PostToolUse CronDelete: remove by id | met | 299-302 |
| PostToolUse CronList: reconcile = exactly returned jobs; wakeup-own-job guard (~1 ms slack, known-id exempt); missing `recurring` → false; refresh next_fire_at; keep created_at/expires_at for known ids; new ids follow the CronCreate rule | met | 303-314, 226-279; tests `TestCronListReconcile` (6). Caveat: a *failed* CronList wipes crons (Issue 2) |
| PostToolUse ScheduleWakeup: fire_at = scheduledFor verbatim, replaces, `stop: true` → null | met | 315-326 |
| SessionStart startup/resume: drop non-durable crons + wakeup | met | 341-349 |
| SessionStart clear: adopt same-cwd park within 30 s, crons AND wakeup, park consumed | met | 355-375; tests `TestClearAdopt` |
| SessionStart compact: nothing | met | 352 |
| SessionEnd clear: park to `pending-clear-<cwd hash>.json` with in-JSON `pending_clear_at`; fresh park wins | met | 383-419; interleaving caveat in Issue 6 |
| SessionEnd other reasons: delete | met | 420; test covers `prompt_input_exit` and `other` |
| Sweep mirrors > 30 d on any SessionStart; never `.lock` | met | 423-437, dispatched at 447-448; measured below |
| Invocation: stdin JSON, dispatch on `hook_event_name`, no CLI flags | met | 444-466 |
| Fail open: any error → exit 0, no stdout; debug log only with `CLAUDE_HOOK_DEBUG=1` | met | 96-106, 458-466; tests assert `(returncode, stdout) == (0, "")` on every path |

### §B Status line segment

| Requirement | Status | Evidence |
|---|---|---|
| `format_timers_segment(status_input, now=None) -> list` | met | `statusline.py:1541` |
| Whole body in `try/except Exception: return []` | met | 1552 / 1659; mutation M12-class test `test_an_exception_inside_the_segment_leaves_the_line_intact` |
| stdlib-only; one mirror read + one tail read | met | imports untouched; measured 2.8–4.1 ms with a 512 KB tail (§Timing) |
| Rule 1: no file / corrupt / wrong `v` → `[]` | met | 1553-1560; tests |
| Rule 2: fired detection — one-shot by `scheduledTaskId`; wakeup by `loop_wakeup` + timestamp ≥ fire_at − 5 s and ≥ set_at; recurring NOT dropped by id | met | 1509-1539, 1562-1567 (slack and bound), 1587 (`not recurring` guard) |
| Rule 3: prune in memory — fired one-shots/wakeups dropped; expired recurring dropped; overdue shown `due`, dropped past 6 h | met | 1585-1632 (drop at 1596-97 and 1626-30) |
| Rule 4: `next_fire_at` while future, else recompute; matcher `*`, lists, ranges, `*/n`; Vixie dom-OR-dow; horizon `min(expires_at, now+31d)`; fallback `human` | met | 1403-1494 (OR at 1477-78), horizon at 1599-1604 |
| Rule 5: `[]` when empty; one / several / due / HH:MM vs `Dec 31 23:07`; label 24 chars with `…`; wakeup counts as timer | met | 1633-1657; "several with first due" → `⏰ N · due "…"` and "several with no-time first" → `⏰ N · "human"` are consistent extensions of the spec's examples |
| Rule 6: after cache, before quota | met | 1690; asserted by index comparison in the test |
| `CLAUDE_TIMERS_STATE_DIR` on both sides; same default | met | hook 70-74, statusline 1396-1398 |

### §C Installer

| Requirement | Status | Evidence |
|---|---|---|
| `feature_statusline_modules` → `timers_hook.py` | met | `install.sh:165` |
| `MODULE_OWNERS[timers_hook.py]="statusline"`, `REQUIRED_HOOKS` entry | met | 1681, 144 |
| `_install_modules` + create `~/.claude/timers/` | met | 227-228 |
| Three guarded entries, exact matchers `CronCreate|CronDelete|CronList|ScheduleWakeup` / `*` / `*`, command `[ -f <script> ] || exit 0; python3 <script>` | met | 229-240; asserted verbatim by the wiring test |
| Probe = old check AND module present AND PostToolUse wiring | **partially met** | 168-179: the `statusLine`-wiring jq's exit status is discarded (Issue 1); artifact and timers checks work |
| Uninstall: entries by script path, module refcounted, `~/.claude/timers/` removed | met | 272-276 + shared machinery 3379-3405; keep-awake/amux entries proven to survive by test |
| `posttool_hook.py` untouched | met | not in the diff |
| Nothing outside `ext_*` calls `crontab`/`systemctl`/`loginctl`/`tmux set`/`ln -s` | met | grep of the diff: no hits |

### §Tests, §Done when

- Hook bullets: every listed case has a test (36 counted). Status-line bullets: every
  listed case has a test (37, standalone script, correctly **outside** `run_all_tests.py`,
  listed in the README test section at `.claude/statusline/README.md:350`). Installer
  bullets: all 8 present, including `TestModuleOwnersMatchFeatureLists` (existing).
- Tests assert actual values (mirror contents, exact segment strings, exit codes); no
  `skipTest`, no vacuous `except: pass` (grep clean). Two protection gaps surfaced only
  by mutation (Issues 4, 5).
- Counts: suite gains exactly 44 (36 hook + 8 installer) over the manager's 3617
  baseline → expect ~3661 OK / 2 skipped at the full-suite gate (not run here, per brief).
- §Done when "Pending timers show / finished timers disappear": satisfied by the
  segment logic plus the event table, by construction and by tests. **Live rollout
  (`./install.sh` + scratch-project checklist) is not done** — correctly deferred to the
  manager per the brief; the implementer flagged it as a blocker in its report.

### Rev 2 → Rev 3 task-file edits (judgement)

Every rewritten row is supported by the open-questions report: the CronList row's
wakeup-own-job guard (O2b: the wakeup *is* a CronList job with `nextFireAt ==
scheduledFor`); the ScheduleWakeup row's "scheduledFor verbatim" (F10 minute-rounding)
and replace semantics (O1); the clear-adopt / clear-park / other-delete split with crons
AND wakeup carried (O2 + O2b, including the 130–250 ms timing and the status line seeing
the new id in the same second); F7–F10 match the report's evidence verbatim. The
compact row honestly says "unverified live". No other part of the spec was weakened —
§B rules 2–5 and §C/§Tests/§Done-when read as the operator's original text.

### I1–I5 (judgement)

- **I1** — faithful. §B rule 4 ("next fire of a recurring job … otherwise compute")
  governs recurring jobs; rule 3's `due` therefore lands on one-shots and wakeups,
  which have no cron to recompute. Not a weakening.
- **I2** — reasonable, but the "missing data beats wrong data" claim holds only when
  adoption happens in park order (verified: A-end, B-end, A-start, B-start → A correct,
  B missing). With adoption reversed (…, B-start, A-start) **B shows A's timers** —
  wrong data is displayed (Issue 6).
- **I3** — decision sound; the stated mtime rationale is slightly off (the temp file's
  mtime *is* the park moment), but `pending_clear_at` inside the JSON is more robust
  than mtime either way. No action needed.
- **I4** — faithful: "truncated to 24 chars with `…`" = 23 + `…` = 24 total; the test
  asserts `len == 24`; the §B example string is illustrative and shorter than 24, so the
  normative sentence correctly wins.
- **I5** — sound and consistent with the existing `CLAUDE_KEEP_AWAKE_STATE_DIR`
  convention; defaults resolve to the same `~/.claude/timers` on both sides (verified).

## Issues Found

### Issue 1: [severity: MEDIUM] — probe no longer checks that statusline.py is wired

- **File:** `install.sh:173-175` (`feature_statusline_probe`)
- **Problem:** The pre-59 probe ended with the `statusLine.command contains $dir` jq, so
  its exit status was the probe result. Task 59 appended the timers checks after it
  without `|| return 1`, and a bash function returns only the **last** command's status
  (`set -e` is intentionally off, per the header comment). The statusLine-wiring check
  is now dead: with `statusLine` removed from settings.json but the timers wiring
  intact, the probe passes and the installer reports the feature up to date.
- **Fix:** `|| return 1` after the first jq (keep-awake's probe shape), plus a test
  "probe fails when the statusLine wiring is missing" — that case is currently untested,
  which is why this survived.

### Issue 2: [severity: MEDIUM] — a failed CronList wipes the mirror's crons

- **File:** `.claude/hooks/timers_hook.py:288` and `304-314`
- **Problem:** A non-dict `tool_response` (missing, null, or a plain error string from a
  failed call) is coerced to `{}`, so `jobs` is absent, reconcile builds `crons = []`,
  and the mirror is written. Verified live: after a failed CronList the recorded jobs
  are gone, so the status line shows nothing until the next successful CronList. Every
  other tool no-ops on failure (CronCreate returns before writing; a failed
  ScheduleWakeup keeps the previous wakeup — verified), so reconcile is the odd one out.
- **Fix:** Reconcile only when `jobs` arrived: `if isinstance(jobs, list): …reconcile…`
  and skip the write otherwise (or leave `mirror["crons"]` untouched when
  `"jobs" not in tool_response`).

### Issue 3: [severity: MEDIUM] — the lock is blocking, with no time bound

- **File:** `.claude/hooks/timers_hook.py:184`
- **Problem:** Verified by holding `.lock` from another process: the hook blocks
  indefinitely (still blocked at 6 s) instead of exiting 0 without a partial write.
  §A says the hook "must never block or slow a tool call"; a pathologically stuck
  holder (SIGSTOP/D-state; ordinary death releases `flock`) would stall every
  subsequent timers hook until Claude Code's own hook timeout kills it. Mitigations:
  this is exactly the shipped `keep_awake_hook.py` convention (`session_lock`, line
  306, also plain `LOCK_EX`), and no partial write is possible (the write happens
  inside the lock, atomically).
- **Fix (if wanted):** `LOCK_NB` in a short bounded retry (e.g. 5 × 100 ms) then exit 0
  — but apply the same change to keep-awake for consistency, or accept the repo-wide
  convention and close this as won't-fix.

### Issue 4: [severity: LOW] — test gap: recurring job wrongly dropped by `scheduledTaskId` is not caught

- **File:** `.claude/statusline/test_timers.py` (missing case), guard at `statusline.py:1587`
- **Problem:** Mutation: dropping the `not recurring` guard made the segment drop fired
  recurring jobs — **all 37 tests stayed green**. §B rules 2–3's one-shot/recurring
  distinction is currently protected on one side only.
- **Fix:** Add a test: recurring job whose `scheduledTaskId` appears in the transcript
  tail with a stale `next_fire_at` must recompute and still render.

### Issue 5: [severity: LOW] — test gap: the sweep deleting `.lock` is not caught

- **File:** `tests/test_unit_timers_hook.py:484` (assertion), sweep at `timers_hook.py:429-437`
- **Problem:** Mutation: removing the extension filter (sweep deletes `.lock` too) —
  suite stayed green. The test's `assertTrue(lock.exists())` passes vacuously because
  `MirrorLock.__enter__` re-creates `.lock` in the same hook run that just swept it.
- **Fix:** Assert the inode (`st_ino`) or mtime of `.lock` is unchanged across the run.

### Issue 6: [severity: LOW] — I2's "missing data beats wrong data" fails when adoption order is inverted

- **File:** `.claude/hooks/timers_hook.py:396-411` (park) and `355-375` (adopt)
- **Problem:** Verified by driving both interleavings through the hook: A-end,
  B-end, A-start, B-start → A correct, B missing (claim holds). A-end, B-end,
  **B-start, A-start** → B adopts A's park and **shows A's timers** (wrong data),
  A gets nothing. Requires two `/clear`s in one cwd inside the ~250 ms adopt window;
  display-only, self-heals on the next reconcile/fire.
- **Fix (optional):** stamp the park with the dead session's id and have adopt compare
  it to `payload.get("previous_id")` if such a field ever appears in the payload; or
  accept and document. Given the window, accepting is defensible.

### Issue 7: [severity: LOW] — CronList/CronDelete in a session with no mirror creates an empty mirror file

- **File:** `.claude/hooks/timers_hook.py:290` + `331`
- **Problem:** Verified live: `CronList` → `{"jobs": []}` with no mirror writes
  `{"v":1,…,"crons":[],"wakeup":null}`. Per the brief, either behaviour is acceptable —
  **this implementation keeps it**: the file is deleted at `SessionEnd` (any non-clear
  reason), or swept after 30 days if the process was killed. Only sessions that
  actually invoke cron tools leave one, so no busy-machine leak.

### Issue 8: [severity: LOW] — the 50 ms target in the task file has no recorded result

- **File:** `tasks/59_timers_in_statusline.md:154`
- **Problem:** §A still says "The target is under 50 ms." with no measured outcome, and
  the target is unattainable on this workstation (bare `python3 -c pass` ≈ 47 ms
  median, measured; the implementer measured 53–55 ms). The finding lives only in the
  implementation report's Blockers.
- **Fix:** Record the measured floor next to the target (one line, as was done for the
  other experiments), and decide whether to re-spec the target as "delta over a trivial
  hook" (≈ 16–30 ms here).

### Issue 9: [severity: LOW] — unknown events still take the lock and create the directory

- **File:** `.claude/hooks/timers_hook.py:449` (`with MirrorLock():`)
- **Problem:** `handle_event` acquires the lock before dispatching, so an empty/unknown
  payload creates `~/.claude/timers/` and `.lock` (no mirror file — that much is
  correct). Harmless I/O on a path the installer creates anyway; dispatching inside the
  `try` on the event first would avoid it.

### Issue 10: [severity: LOW] — one semantically-corrupt job value blanks the whole segment

- **File:** `.claude/statusline/statusline.py:1580-1604` (float conversions inside the
  single outer `try`)
- **Problem:** A JSON-valid mirror with a non-numeric `expires_at`/`next_fire_at` string
  raises inside the loop, and the outer `except` returns `[]` — every timer for that
  session disappears, not just the bad record. Only reachable via hand-edited mirrors
  (the hook always writes numbers or null). Fail-safe direction, worst case is a
  missing segment.
- **Fix (optional):** per-job `try/except: continue`.

## Code Quality Notes

- The hook is disciplined: no `print` anywhere, single `exit 0` funnel, `os.replace`
  temp files in the target directory, `stderr` never written. Status-line integration is
  one line in `render_status_line`; helper names (`_parse_cron_field`, `_next_cron_fire`,
  …) collide with nothing pre-existing.
- The cron search is day-stepped (build candidate days first, expand hour×minute only on
  matching days) — a never-matching cron costs ~31 day checks; measured 4.1 ms end-to-end
  including a 512 KB tail read. The `'"scheduled"' not in line` pre-filter avoids
  `json.loads` on nearly all tail lines.
- Tests drive the real hook via subprocess (as the installer wires it) and the real
  status line end-to-end with an empty `PATH`; fixtures use the F2/F3 payload shapes
  verbatim. Time-zone safety is done right: expected renderings are built with
  `datetime.fromtimestamp`/naive local epochs (matching the local-time renderer), fired
  stamps are built as explicit UTC `…Z` strings — the suite passes in any TZ.
- The debug log always targets `$HOME/.claude/timers_hook_debug.log` regardless of
  `CLAUDE_TIMERS_STATE_DIR`; the tests isolate it by overriding `HOME` (verified: the
  real file does not exist). Fine as built; worth remembering if a future test ever sets
  the debug flag without redirecting `HOME`.
- `UNINSTALL_HOOK_SCRIPTS`/`_merge_hooks_owned` handle the shared-event ownership
  correctly; reinstall dedup comes from the re-wire-by-(event, script) rule, proven by
  the double-install test.
- Doc check: `.claude/statusline/README.md` (sample rows, timers section, test list) and
  `docs/installer.md` match the code, including the probe change and uninstall behaviour.

## Mutation proofs

Protocol per mutation: `cp <file> /tmp/task59_review_<n>.bak` → mutate → run the named
suite → `cp` back → sha256 of restored file compared equal to backup (all 11 restored
byte-identical; the ten-file sha256 gate passes afterwards). Six are independent redos
of the implementer's list, five are my own.

| # | Mutation | Suite run | Result |
|---|---|---|---|
| M1r | reconcile resets `created_at` for known ids | unit_timers_hook | RED — `test_reconcile_drops_vanished_jobs_and_keeps_created_at` |
| M3r | `SessionEnd clear` deletes instead of parking | unit_timers_hook | RED — 5 tests incl. `…renames_to_pending_clear`, `…adopt_crons_and_wakeup…` |
| M4r | adoption ignores the 30 s window | unit_timers_hook | RED — `test_adoption_is_refused_after_the_30s_window` |
| M11 | dom/dow ANDed instead of ORed | test_timers.py | RED — `test_day_of_month_and_day_of_week_are_ored` |
| M13 | guarded command → plain `python3` | TestTimersHookWiring | RED — guarded-form + removes-script tests |
| M14 | probe drops the timers module check | TestTimersHookWiring | RED — `test_probe_fails_when_the_module_is_missing` |
| O_a | recurring jobs dropped by `scheduledTaskId` (guard removed) | test_timers.py | **GREEN — test gap (Issue 4)** |
| O_b | label truncation off by one (23 total) | test_timers.py | RED — 10 tests incl. `…truncated_to_24_chars…` |
| O_c | adopt carries wakeup but drops crons | unit_timers_hook | RED — `test_clear_adopts_crons_and_wakeup_under_the_new_id` |
| O_d | sweep deletes `.lock` | unit_timers_hook | **GREEN — test gap (Issue 5)** (first attempt ran the wrong suite; redone correctly before concluding) |
| O_e | due-first ordering inverted (reverse time) | test_timers.py | RED — `test_due_sorts_before_future_timers`, `…count_and_the_soonest` |

Behaviour probes (no mutation): failed-CronList wipe (Issue 2), failed-ScheduleWakeup
no-op (correct), empty-mirror creation (Issue 7), lock-blocks-forever (Issue 3), both
double-clear interleavings (Issue 6).

## Suite results

All runs after the last tree write (the final mutation restore). Full output logs in
`/tmp/t59rev/`.

| Command | Result |
|---|---|
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_timers_hook` | Ran 36 tests — OK |
| `… --module unit_installer` | Ran 239 tests — OK (374.7 s) |
| `… --module unit_keep_awake` | first run: Ran 34 — FAILED (errors=2, subprocess `TimeoutExpired` under load; this diff touches neither `keep_awake_hook.py` nor its tests) · re-run: **Ran 34 tests — OK** |
| `python3 .claude/statusline/test_timers.py -v` | Ran 37 tests — OK |
| `python3 .claude/statusline/test_cost_engine.py` | Ran 10 — OK |
| `… test_deepseek_pricing.py` | Ran 12 — OK |
| `… test_additional_vendor_pricing.py` | Ran 17 — OK |
| `… test_hardening.py` | Ran 15 — OK |
| `… test_glm_quota.py` | Ran 40 — OK |
| `… test_subagent.py` | Ran 35 — OK |
| `… test_cache_freshness.py` | Ran 50 — OK |
| `python3 -m py_compile` on all 6 changed/new Python files; `bash -n install.sh` | PASS |

Expected full-suite gate: 3617 + 44 = **~3661 OK, 2 skipped** (suite count verified by
method count: 36 + 8; the 37 statusline tests are outside `run_all_tests.py` by the
repo's convention).

### Final gate

`sha256sum -c /tmp/task59_sha_before_review.txt` → **all ten files: OK** (exit 0).

`git status --short`:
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
Matches the expected shape exactly (`plugins/agent-rows/tsconfig.json` untouched, as
instructed). `~/.claude/timers` and `~/.claude/timers_hook_debug.log` confirmed absent;
`./install.sh` was never run.

## Timing

Installed form `[ -f <script> ] || exit 0; python3 <script>`, representative F2
`CronCreate` payload, isolated state dir, n=25 (this workstation, under load):

- Hook: min 71.2 ms, **median 91.4 ms**, p90 111.3 ms, max 114.4 ms.
- Floor: bare `python3 -c pass` median 47.0 ms; `python3 -c "import json,hashlib,fcntl"`
  median 75.7 ms → the hook's own work is ≈ 16 ms over the import floor.
- Confirms the implementer's finding: **the 50 ms target is unattainable here** — the
  interpreter alone exceeds it. No avoidable import remains (`fcntl`/`hashlib`/`json`/
  `os`/`sys`/`time` are all needed; `tempfile`/`pathlib`/`typing` deliberately excluded).
  The shipped hook is leaner than `keep_awake_hook.py`'s no-op. The task file must
  record the measured result (Issue 8).
- Sweep: 3201 files (3000 fresh + 200 stale + tmp litter + old `.lock`) → 86.2 ms
  total including interpreter (~40 ms of sweep work); stale swept, fresh and `.lock`
  kept, no stdout.
- Segment (512 KB transcript tail): 2.8 ms/call (fired one-shot), 4.1 ms (never-matching
  cron, full 31-day horizon), 4.0 ms (weekly cron recompute). One mirror read + one tail
  read per 30 s refresh — within the §B budget.

## Questions for User

1. Lock policy (Issue 3): accept the blocking-`flock` repo convention (keep-awake has
   the same exposure, bounded by Claude Code's hook timeout), or add a bounded
   non-blocking retry to both hooks?
2. Issue 2 (failed CronList wipes crons): recommend fixing before commit — one-line
   guard plus a test. Confirm.
3. Issue 8: shall the task file record the measured timing floor next to the 50 ms
   target, and is the target re-spec'd as "delta over a trivial hook"?
