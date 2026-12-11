# Task 59 — Show pending timers (CronCreate / ScheduleWakeup) in the status line

**Status:** deployed and live-verified 2026-12-11 (`c3fac07`, `6e94e40`; full suite: 3674 tests, OK) · **Type:** feature (statusline + new hook module + installer) · **Created:** 2026-12-09 · **Rev:** 3

> Rev 2 (2026-12-09), after review:
> - The open questions about hook payloads and fired timers were answered by experiment (§Facts).
> - Fired timers are detected from the transcript instead of with a 60 s grace.
> - Durable jobs: the `scheduled_tasks.json` read is dropped.
> - The segment can no longer take the whole status line down.
> - The installer wiring follows the keep-awake pattern, and the statusline tests are wired into the suite.

> Rev 3 (2026-12-11), O1–O3 answered by live experiment on Claude Code 2.1.341
> (evidence in `agents_output/59_open_questions_report.md`, including the O2b follow-up):
> - O1: a second `ScheduleWakeup` replaces the first — `wakeup` stays a single object (F7).
> - O2: jobs AND the pending wakeup survive `/clear` under a NEW session id — the
>   rename/adopt branch applies, and a `/loop` wakeup is itself a `CronList` job that
>   reconcile must not double-count (F8). The affected events-table rows are rewritten.
> - O3: subagents have the cron tools but not `ScheduleWakeup`; their hook payloads carry
>   the parent's `session_id` — no design change (F9).
> - `nextFireAt`/`scheduledFor` can arrive as epoch-ms floats; `scheduledFor` is
>   minute-rounded even when `wasClamped` is false (F10).

## Problem

Agents often say they will do something later ("I'll check back in 20 minutes", "I'll report when the
deploy finishes") and then end the turn without scheduling anything. Nothing wakes them, so the follow-up
never happens. The operator only finds out by noticing the silence.

There is no way to see from the terminal whether a session has anything scheduled. If the status line
showed the pending timers, a promise with no timer behind it would be obvious at a glance: the agent says
"I'll check back" and no `⏰` appears.

## Decisions (operator, 2026-12-09)

- **D1.** Visibility in the status line is enough. A Stop hook that blocks "promise without a timer" turns was
  considered and is **out of scope**.

## Facts (verified 2026-12-09, Claude Code 2.1.340)

**F1. The status line can't see session-only jobs.** `CronCreate` jobs live in Claude Code's memory
("Session-only (not written to disk, dies when Claude exits)"). The status line command has no other way to
learn about them, so a hook has to mirror them.

**F2. PostToolUse fires for all four tools, and `tool_response` is structured.** This was captured with a
logging hook in a headless scratch session (`claude -p --setting-sources project --settings <hooks>`).
Every payload also carries `session_id`, `cwd`, `tool_use_id`, `hook_event_name`.

| Tool | `tool_input` | `tool_response` |
|---|---|---|
| `CronCreate`, one-shot | `{cron: "7 23 31 12 *", prompt, recurring: false}` | `{id: "49ed29a6", humanSchedule: "7 23 31 12 *", recurring: false, durable: false, nextFireAt: 1798744020000}` |
| `CronCreate`, recurring | `{cron: "7 3 * * 1", prompt, recurring: true, durable: true}` | `{id: "370da734", humanSchedule: "Every Monday at 3:07 AM", recurring: true, durable: false, nextFireAt: 1797205020000, maxAgeMs: 2592000000}` |
| `CronDelete` | `{id}` | `{id}` |
| `CronList` | `{}` | `{jobs: [{id, cron, humanSchedule, prompt, durable, nextFireAt, recurring?}]}`: `recurring` is **absent** on one-shots; no `maxAgeMs` |
| `ScheduleWakeup` | `{delaySeconds, reason, prompt}` | `{scheduledFor: 1796210400000, clampedDelaySeconds, wasClamped}` (from transcripts; not captured by the probe, since it only exists in `/loop` dynamic mode) |

- **Times are epoch milliseconds.**
- **Older builds' recurring jobs** came without `nextFireAt` and `maxAgeMs` (transcript of 2026-10, "Auto-expires
  after 7 days"). Newer builds send `maxAgeMs` = 30 days.
- **`durable: true` was requested but `durable: false` came back**, and no `.claude/scheduled_tasks.json` was
  written. In this build every job is session-only in practice.

**F3. Fired timers are visible in the transcript.** When a job fires, its prompt is recorded as a `type: "user"`
entry with `turnOrigin: "scheduled"`, `isMeta: true` and a `scheduledTaskId`. Across 63 such records in local
transcripts:
- **A `CronCreate` job firing** has `wakeupSource: "schedule_wakeup"` and `scheduledTaskId` equal to the
  job id from `CronCreate` (e.g. `948e8ae7`, fired at its `nextFireAt` to the second).
- **A `ScheduleWakeup` firing** has `wakeupSource: "loop_wakeup"`. Its `scheduledTaskId` is an internal id that
  the `ScheduleWakeup` response never exposes, so it has to be matched by time: `timestamp` ≈ `scheduledFor`.

**F4. Jobs fire only while the REPL is idle** (from the tool's own text: "not mid-query"). A timer whose time
has passed while the agent is busy is **still pending**. It fires as soon as the turn ends.

**F5. One-shots auto-delete after firing, and recurring jobs auto-expire after `maxAgeMs`.** Neither event
reaches a hook.

**F6. Where the code lives:**
- **Status line:** `.claude/statusline/statusline.py`, installed to `~/.claude/statusline/` by the `statusline`
  feature (`install.sh` ~158–215). It runs every 30 s (`refreshInterval`) and gets `session_id`, `cwd` and
  `transcript_path` on stdin.
- **`render_status_line` (~1382) has no per-segment error handling.** The catch-all in `main()` replaces the
  *whole* line with `Claude | ctx ?` on any exception.
- **`_read_transcript_tail(path, limit)` (~1144)** already exists for the cache segment.

**F7 (O1, verified 2026-12-10 live `/loop` run, 2.1.341).** Two `ScheduleWakeup` calls in one turn are both
accepted, but only the **second** ever fires — exactly one "next wakeup" exists at any time. `wakeup` stays a
single object; no list. Evidence: `agents_output/59_open_questions_report.md` §O1 (session `7f1b8b72`, one
firing for call B, nothing at call A's time; 64 mined adjacent SW pairs agree).

**F8 (O2 + O2b, verified 2026-12-10/11 interactive sessions, 2.1.341).** `/clear` keeps every job — recurring,
one-shot **and** the pending wakeup — with job ids unchanged, but the **session id changes**
(`SessionEnd` `reason: "clear"` with the old id, then `SessionStart` `source: "clear"` with the new id
130–250 ms later; the status line is re-invoked in the same second with the NEW `session_id` and
`transcript_path`). The pending wakeup survives `/clear` and still fires in the new session. **A `/loop`
wakeup is itself a session-only cron job that `CronList` exposes**: same `scheduledTaskId` the firing record
carries, `nextFireAt` == the wakeup's `scheduledFor`, a daily-looking cron (`58 0 * * *`) — it auto-deletes
after firing. `SessionEnd.reason` values seen: `clear`, `prompt_input_exit` (interactive `/exit`), `other`
(headless exit). `SessionStart.source` values seen: `startup`, `clear`. Evidence:
`agents_output/59_open_questions_report.md` §O2, §O2b.

**F9 (O3, verified 2026-12-10 headless run, 2.1.341).** Subagents have `CronCreate`/`CronDelete`/`CronList`
(and `Monitor`) but **not** `ScheduleWakeup`. Their cron calls fire `PostToolUse` with the **parent's**
`session_id` and `transcript_path` plus an `agent_id` field; a subagent-created job shows in the parent's
`CronList`. No design change: the mirror keyed on `session_id` already lands subagent jobs in the parent's
mirror; `agent_id` is ignored. Evidence: `agents_output/59_open_questions_report.md` §O3.

**F10 (payload anomalies, 2.1.341).** `nextFireAt`/`scheduledFor` arrive as epoch-ms values that may be
**floats with fractional milliseconds** (e.g. `1796934962183.5159`) — parsers accept int and float.
`ScheduleWakeup`'s `scheduledFor` is **rounded up to the minute** even when `wasClamped` is false (call at
20:39:28Z + 60 s → 20:41:00Z), so the mirror must use `scheduledFor`, never now + delay. Evidence:
`agents_output/59_open_questions_report.md` §"F2 re-check" and §"Anomalies".

## Design

### A. Hook module `timers_hook.py` (new, `.claude/hooks/`)

It keeps one mirror file per session, `~/.claude/timers/<key>.json`.
- `<key>` = `sha256(session_id)[:16]`, the same function as `statusline.py`'s `_safe_session_key`.
  **Duplicate the three-line helper; don't import across directories.** The installed hook and the installed
  status line live in different dirs. The file path and format below are the contract between them.
- Writes are atomic (temp file + `os.replace`) under an `fcntl` lock on `~/.claude/timers/.lock`, because
  parallel tool calls run the hook concurrently.

```json
{
  "v": 1,
  "session_id": "…",
  "updated_at": 1796648000.0,
  "crons": [{"id": "948e8ae7", "cron": "2 17 7 12 *", "human": "2 17 7 12 *", "recurring": false,
             "durable": false, "next_fire_at": 1796648520.0, "created_at": 1796648000.0,
             "expires_at": null, "label": "Dec 7 release, sheet step A-recheck…"}],
  "wakeup": {"fire_at": 1796210400.0, "set_at": 1796208600.0, "label": "Fallback heartbeat while…"}
}
```

All times in the file are epoch **seconds** (the hook converts).

| Event | Effect on the mirror |
|---|---|
| `PostToolUse` `CronCreate` | Add or replace by `id`. `label` = first line of `tool_input.prompt`, at most 60 chars. `created_at` = now. `expires_at` = `created_at + maxAgeMs/1000` if given; else `created_at + 7 d` for recurring jobs; `null` for one-shots. `recurring` = the response field, falling back to `tool_input.recurring`, default `false`. |
| `PostToolUse` `CronDelete` | Remove by `id`. |
| `PostToolUse` `CronList` | **Reconcile:** `crons` becomes exactly the returned `jobs`, minus the pending wakeup's own job (F8): a returned job not already known by `id` whose `nextFireAt` matches `wakeup.fire_at` (float, ~1 ms slack) is the wakeup's own cron — skip it; a user job for the same minute is already in `crons` by id from its `CronCreate`, so it is kept. Missing `recurring` means `false`. Refresh `next_fire_at` from `nextFireAt` (int or float ms, F10). Keep `created_at`/`expires_at` for ids already known; for new ids, `created_at` = now and `expires_at` follows the `CronCreate` rule. |
| `PostToolUse` `ScheduleWakeup` | `wakeup` = `{fire_at: scheduledFor/1000, set_at: now, label: tool_input.reason (first line, 60 chars)}` — `scheduledFor` verbatim, never now + delay (F10). This replaces any earlier wakeup (F7). A call with `tool_input.stop == true` sets `wakeup` to `null`. |
| `SessionStart`, source `startup` or `resume` | Drop `crons` with `durable: false`, and drop `wakeup`. The restart killed them (F1). |
| `SessionStart`, source `clear` | **Adopt** (F8): if `pending-clear-<sha256(cwd)[:16]>.json` exists and its `pending_clear_at` is within 30 s, write its `crons` AND `wakeup` under the new session key (session_id = the new id, drop `pending_clear_at`), then delete the parked file. Never adopt a stale or foreign-cwd park. |
| `SessionStart`, source `compact` | Nothing (jobs survive compaction; unverified live, but no evidence they die). |
| `SessionEnd`, reason `clear` | **Park** (F8): rename the mirror to `pending-clear-<sha256(cwd)[:16]>.json`, adding a `pending_clear_at` = now timestamp inside the file. If a fresh (< 30 s) park already exists for this cwd — another session cleared moments ago — keep it and drop this mirror instead (missing data beats wrong data; see I2 below). |
| `SessionEnd`, any other reason | Delete the mirror file (`prompt_input_exit`, `other`, …; F8). |
| `SessionStart`, any source | Also sweep the directory: delete mirror files untouched for more than 30 days. `SessionEnd` doesn't run when a process is killed. |

**Invocation:** `timers_hook.py` reads the hook JSON on stdin and dispatches on `hook_event_name`. There are
no CLI flags.

**Fail open:** any error is logged to `~/.claude/timers_hook_debug.log` when `CLAUDE_HOOK_DEBUG=1`, and the hook
exits 0 with no stdout. It must never block or slow a tool call. The target is under 50 ms.

### B. Status line segment

Add `format_timers_segment(status_input, now=None) -> list` to `statusline.py`.
- The **whole body is inside `try/except Exception: return []`**. Per F6, an exception here would otherwise
  blank the entire line.
- It is stdlib-only, and adds nothing to the status line's run time beyond one small file read and one
  transcript tail read.

1. **Read** `~/.claude/timers/<key>.json`. No file, a corrupt file or a different `v`: return `[]`.
2. **Find fired timers (F3).** Read the transcript tail (`_read_transcript_tail`, 512 KB) once, and collect the
   `type: "user"` entries that have `turnOrigin == "scheduled"`.
   - A one-shot cron is **fired** if any of them has `scheduledTaskId == id`.
   - The wakeup is **fired** if one of them has `wakeupSource == "loop_wakeup"` and a `timestamp` at or after
     `fire_at - 5 s`, and at or after `set_at`.
3. **Prune, in memory only.** The status line never writes the mirror, so the hook stays its only writer.
   - **Fired one-shots and fired wakeups:** drop them.
   - **Recurring jobs past `expires_at`:** drop them.
   - **Overdue but not seen firing** (F4: the agent is busy, or the record has scrolled out of the tail):
     keep them and show them as **due**. Drop them once they are more than 6 h overdue.
4. **Next fire of a recurring job.** Use `next_fire_at` while it is in the future. Otherwise compute it from the
   5-field `cron`, in local time:
   - **Matcher:** stdlib-only. Support `*`, lists, ranges and `*/n` steps.
   - **Day fields:** standard Vixie semantics. When both day-of-month and day-of-week are restricted, either
     may match.
   - **Search:** step minute by minute from now up to `min(expires_at, now + 31 d)`. That is at most about
     45k iterations, a few ms.
   - **Fallback:** if nothing matches, or the cron doesn't parse, show `human` with no time.
5. **Render.** Nothing pending: return `[]`, so there is no segment at all. Otherwise one segment, sorted by
   time (due first):
   - one timer: `⏰ 17:02 "Dec 7 release, she…"`;
   - several: `⏰ 3 · next 17:02 "Dec 7 release, she…"`;
   - overdue: `⏰ due "…"`;
   - time: `HH:MM` when within 24 h, else `Dec 31 23:07`. The label is truncated to 24 chars with `…`;
   - a wakeup counts as a timer; its label is the `reason`.
6. **Placement:** in `render_status_line`, right after `*format_cache_segment(status_input)` and before
   `*quota_segments`.

**Subagents:** the `agent-rows` mod (task 54) is **out of scope**. Subagents can call the cron tools and their
hook payloads carry the parent's `session_id` (F9), which the mirror keys on; `agent_id` is ignored.

### C. Installer (follow the keep-awake feature, `install.sh` ~860–905)

- `feature_statusline_modules()` → `echo "timers_hook.py"`.
- `MODULE_OWNERS[timers_hook.py]="statusline"` (~1630) and `REQUIRED_HOOKS` (~127). The installer
  self-check and `TestModuleOwnersMatchFeatureLists` enforce that these three lists agree.
- `feature_statusline_install`:
  - call `_install_modules`;
  - create `~/.claude/timers/`;
  - add three entries to `HOOKS_JSON`. Each uses keep-awake's **guarded command form**,
    `[ -f <script> ] || exit 0; python3 <script>`, so a session started before an uninstall doesn't fail its
    tool calls:
    - `PostToolUse` with matcher `CronCreate|CronDelete|CronList|ScheduleWakeup`;
    - `SessionStart` with `*`;
    - `SessionEnd` with `*`.
- **Probe:** the current check (`statusline.py` present and wired) **AND** `timers_hook.py` present **AND** a
  `PostToolUse` command containing it. Existing installs then show as needing the update.
- **Uninstall:** remove the hook entries (by script path), the module (refcounted through `MODULE_OWNERS`)
  and `~/.claude/timers/`.
- **Don't** extend `posttool_hook.py`. It belongs to the `telegram` feature, and the timers must work without
  Telegram.

## Open questions

All three were resolved by the live experiments recorded under §Facts (F7–F9; full evidence in
`agents_output/59_open_questions_report.md`, including the O2b follow-up):

- **O1 — resolved (F7).** A second `ScheduleWakeup` replaces the first; only the last one fires.
  `wakeup` stays a single object.
- **O2 — resolved (F8).** Jobs survive `/clear` **under a new session id** (the rename/adopt branch), and the
  pending `wakeup` rides along too. Additionally, a `/loop` wakeup is itself a `CronList`-visible cron job,
  so reconcile must not double-count it.
- **O3 — resolved (F9).** Subagents have the cron tools but not `ScheduleWakeup`; their hook payloads carry
  the parent's `session_id` (+ `agent_id`, ignored). No design change.

## Implementation decisions (2026-12-11)

- **I1.** A recurring job past its `next_fire_at` recomputes its next fire from the cron (§B rule 4's
  "otherwise") instead of showing `due` — it is never actually late, it fires at the next idle moment and
  then has a fresh next time. `due` (and the 6 h drop) therefore apply to one-shots and wakeups, which have
  no cron to recompute.
- **I2.** Two sessions in the same cwd clearing within the 30 s park window: the first park wins and the
  second mirror is dropped rather than overwriting it. "Missing data beats wrong data" holds when
  adoption happens in park order (verified 2026-12-11: A ends, B ends, A starts, B starts → A shows
  its own timers, B shows nothing). When the two sessions adopt in the opposite order (B starts,
  A starts), B adopts A's park and shows A's timers until the next reconcile or firing — wrong data,
  but display-only and self-healing, and it needs two `/clear`s in one cwd inside the ~250 ms adopt
  window; accepted as a known edge (verified 2026-12-11).
- **I3.** The parked file carries `pending_clear_at` inside the JSON (mtime survives `os.replace` and would
  read as the last mirror write, not the clear); the same-cwd check comes from the file name's cwd hash.
- **I4.** "Truncated to 24 chars with `…`" is read as 23 chars + `…` = 24 total. The §B example string is
  shorter than that; the normative sentence wins.
- **I5.** The store honours `CLAUDE_TIMERS_STATE_DIR` on both sides (hook and status line);
  `tests/run_all_tests.py` sets it so no test touches the real `~/.claude/timers/`.
- **I6 (2026-12-11, fix pass).** The "under 50 ms" target in §A is **not met, and cannot be met** on
  this workstation by any `python3 <script>` hook — the bare interpreter alone already costs more
  than 50 ms. Measured in the installed form (`[ -f <script> ] || exit 0; python3 <script>`,
  representative F2 `CronCreate` payload, isolated state dir via `CLAUDE_TIMERS_STATE_DIR`, n=25,
  under load): hook median ≈ 89–126 ms across three earlier measurements (load ≈ 11, min ≈ 71–76 ms);
  130.3 ms median in the fix pass (min 105.4 ms, load ≈ 17). Floor: bare `python3 -c pass` ≈ 41–55 ms
  (fix pass: 59.5 ms median), `import json,hashlib,fcntl` ≈ 62–76 ms (fix pass: 102.2 ms median) —
  the hook's own work is ≈ 16–30 ms over the import floor, and no avoidable import remains. For
  comparison the shipped `keep_awake_hook.py` no-op measures ≈ 138–194 ms on the same machine. The
  hook is leaner than that no-op; whether to re-spec the target (e.g. as "delta over a trivial hook")
  is the operator's decision, not this task's. §A's sentence is left as written.
- **I7 (2026-12-11, live-rollout fix).** The workstation's `./install.sh --yes` left the timers entries on
  `SessionStart`/`SessionEnd` but not on `PostToolUse`: `feature_telegram_install` runs after
  `feature_statusline_install` (registry order) and rebuilt `PostToolUse`/`Notification` with a shallow jq
  merge, discarding what earlier features had put on those events — while the installer still reported the
  timers hooks as wired. Telegram now appends to both events (the `((.X // []) + […])` form the other features
  use), so the ownership-scoped merge in `_merge_hooks_owned` keeps every owner's entries; five regression
  tests in `TestTimersHookWiring` cover install, the four-feature combination, the broken-state replay, the
  keep path and the uninstall path.

## Out of scope

- A Stop hook for "promise without a timer" turns (D1).
- `Monitor` watchers, background Bash and background agents. They wake the agent but are not timers.
- Timers in the `agent-rows` mod, Telegram or `epic-driver status`.
- Durable jobs and `.claude/scheduled_tasks.json`. In this build they don't happen (F2). The mirror records
  `durable`, so they can be added later if they come back.

## Tests

- **Hook** (`tests/test_unit_timers_hook.py`; register it in `tests/run_all_tests.py` `TEST_MODULES`, or it never
  runs). Feed it the F2 payloads verbatim:
  - create a one-shot; create recurring jobs with and without `nextFireAt`/`maxAgeMs`;
  - delete; `CronList` reconcile (adds missing jobs, drops vanished ones, keeps `created_at`, treats missing
    `recurring` as a one-shot);
  - wakeup set, replaced and `stop: true`;
  - `SessionStart` `startup`/`resume` clears non-durable jobs, `compact` doesn't, and `clear` adopts the parked
    mirror (crons AND wakeup carried over; refused after the 30 s window or for another cwd; the wakeup's own
    `CronList` job is not double-counted; float `nextFireAt` accepted);
  - `SessionEnd` deletes, except on `clear`, which parks; the 30-day sweep;
  - concurrent writers under the lock;
  - a corrupt mirror is rewritten with exit 0; an unknown tool or malformed stdin gives exit 0 and no stdout.
- **Status line** (`.claude/statusline/test_timers.py`, a standalone script like `test_cache_freshness.py`).
  These scripts are **not** in `run_all_tests.py`, so run it by hand and list it in the statusline README's test
  section. Use fixture transcripts built from the F3 records:
  - no file, a corrupt file or a wrong `v` gives no segment;
  - one timer; several timers give the count, soonest first;
  - a fired one-shot is dropped by `scheduledTaskId`; a fired wakeup is dropped by `loop_wakeup` + time;
  - an overdue timer that hasn't fired shows `due`, and is dropped after 6 h;
  - the recurring next-fire computation across midnight and month end, with day-of-month OR day-of-week
    semantics; an expired recurring job is dropped; an unparseable cron falls back to `human`;
  - a 24 h+ date format and label truncation;
  - the segment's position in `render_status_line`;
  - **an exception inside the segment leaves the rest of the line intact.**
- **Installer** (`tests/test_unit_installer.py`, `CLAUDE_INSTALL_NO_EXTERNAL=1`):
  - the module is copied, and the three entries are wired in guarded form;
  - the probe fails when the hook or its wiring is missing;
  - uninstall removes the entries, the module and the dir;
  - `TestModuleOwnersMatchFeatureLists` passes.

## Rollout

- Run `./install.sh` on the workstation. Edits to repo files don't take effect until it runs.
- **Do the live check outside this repo:** this repo's `.claude/settings.json` sets `statusLine` to
  `/data/sync/work/leangeeks-ai/ai-playground/.claude/statusline/statusline.py`, which doesn't exist. Project
  settings override the user setting, so sessions in this checkout don't run the installed status line. That
  is a separate, pre-existing issue; it's for the operator to decide, and is not part of this task.
- **Live check in a scratch project:**
  - `CronCreate` a one-shot 2 minutes out: `⏰` appears within 30 s, and disappears at the next refresh after it
    fires;
  - a recurring job shows its next fire time; `CronDelete` removes it;
  - `ScheduleWakeup` (in `/loop`) shows, and disappears after it fires;
  - restarting the session (`claude -r`) clears the segment.

### Rollout record (2026-12-11)

- `./install.sh --yes` ran twice on the workstation, between epic-driver ticks. The first run (03:21 local, commit
  `c3fac07`) wired the timers entries on `SessionStart`/`SessionEnd` only: telegram's install step replaced the whole
  `PostToolUse` array (I7). Fixed in `6e94e40`; the second run (04:10) left all 20 hook entries as expected — the
  17 previous ones unchanged plus the three timers entries, each once.
- **Live check against the installed files**, in a scratch project with the operator's user-level hooks left out
  (`--setting-sources project`, verbatim copies of the three installed entries): every item above **PASS**, plus the
  `CronList` reconcile, the `/loop` wakeup not double-counted, `/clear` keeping the timers (the park was adopted
  under the new session id in 122 ms) and `due` shown for a timer overdue while the agent was busy. Claude Code had
  auto-updated to 2.1.345 by then; the experiments in §Facts were taken on 2.1.340/2.1.341. Evidence:
  `agents_output/59_live_check_report.md`.

## Done when

- **Pending timers show:** every session with a pending `CronCreate` job or `ScheduleWakeup` shows `⏰` with the
  next fire time and a label, and a session with nothing pending shows no timer segment.
- **Finished timers disappear:** fired, deleted, expired and restart-killed timers go away without anyone
  touching a file. A timer that is due while the agent is busy shows `due`.
- **O1–O3 are answered** in §Facts.
- **Tests are green:**
  - `tests/run_all_tests.py` (in the background, about 13 min; never in a `pgrep` wait loop);
  - `python3 .claude/statusline/test_timers.py -v`;
  - the existing statusline test scripts.
