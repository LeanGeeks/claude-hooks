# Task 59 — O1/O2/O3 open questions: live experiment report

**Date:** 2026-12-10/11 · **Claude Code:** 2.1.341 (Facts F1–F6 were taken on 2.1.340)
**Scratch area:** `/tmp/task59-oq/` (loghook, hook settings, mining scripts, hook logs, pane captures)
**Hook logs:** `/tmp/task59-oq/hooklog/o3.jsonl` (headless O3 run), `/tmp/task59-oq/hooklog/scratch.jsonl`
(all runs combined; disambiguated by `session_id`)
**Scratch transcripts:** `~/.claude/projects/-tmp-task59-oq-scratch/{58671345,b759ffe7,64275c5e,7f1b8b72}*.jsonl`
Trust dialog accepted interactively in both tmux sessions; `/hooks` panel showed only the 4 project-level
loghook entries, **no user-level hooks** (capture: `/tmp/task59-oq/o2-hooks-panel.txt`) — Telegram stayed quiet.

## O1 — a second ScheduleWakeup replaces the first

**Verdict.** Two `ScheduleWakeup` calls in one turn are both accepted, but only the **second** ever fires —
the first is silently replaced. `wakeup` stays a single object; it does not need to become a list.

**Evidence.** `/loop` dynamic-mode session `7f1b8b72`, both calls at 20:39:28Z (hooklog L14/L15;
transcript L37/L38, tool_results L39/L41 verbatim):
- A: `{delaySeconds: 60, reason: "O1-A", prompt: "O1-TICK-A"}` → `{"scheduledFor": 1796935260000, "clampedDelaySeconds": 60, "wasClamped": false}`; text: *"Next wakeup scheduled for 00:41:00 (in 92s). … the harness re-invokes you when the wakeup fires or a task-notification arrives."*
- B: `{delaySeconds: 150, reason: "O1-B", prompt: "O1-TICK-B"}` → `{"scheduledFor": 1796935320000, "clampedDelaySeconds": 150, "wasClamped": false}`; text: *"Next wakeup scheduled for 00:42:00 (in 152s). …"* — after B the text still names exactly one "next wakeup", the +150 s one.
- Exactly **one** firing: transcript L57 `{"type":"user","timestamp":"2026-12-10T20:42:00.255Z","turnOrigin":"scheduled","isMeta":true,"wakeupSource":"loop_wakeup","scheduledTaskId":"bacb9244"}` carrying prompt `O1-TICK-B`; nothing at ~20:40:20–20:41. Pane: `∷ Claude resuming /loop wakeup (Dec 11 12:42am)` then reply `TICK O1-TICK-B`, no tools. The loop then ended (no further wakeup).
- Mining (1200 transcripts): no assistant turn ever contains two SW calls in one message; 64 adjacent SW
  pairs with no firing between them (`/tmp/task59-oq/mine_o1b.txt`) — e.g. gis `4acd4e6b…jsonl` L224→L261
  (120 s then 180 s, 45 s apart): only the later time ever fired. Consistent with replace; the live run is
  the proof.

**Design impact.** The spec's rule stands as written: `PostToolUse ScheduleWakeup` overwrites the single
`wakeup` object; no list needed. The `stop: true` → `null` rule is unaffected.

## O2 — /clear keeps session-only crons alive, but the session id changes

**Verdict.** This is the **"jobs survive under a new session id"** case: `/clear` keeps the job with its
**job id unchanged**, while the **session id changes** — the rename/adopt protocol in the spec is required.

**Evidence.** Interactive session `b759ffe7` created recurring job (transcript L58, hooklog L9):
`CronCreate {"cron":"*/2 * * * *","recurring":true,"prompt":"O2-PROBE: …"}` → `{"id":"0950fb4d","recurring":true,"durable":false,"nextFireAt":1796934962183.5,"maxAgeMs":2592000000}`.
Pre-clear firing in the OLD transcript L68 (20:36:02Z, `scheduledTaskId 0950fb4d`). After `/clear` (20:37:18Z):
- Post-clear `CronList` (hooklog L12, transcript 64275c5e L59): job `0950fb4d` **still present, same id**,
  `recurring: true`, `nextFireAt` refreshed to 1796935082183.5.
- It kept firing in the **NEW** transcript `64275c5e…jsonl` at L68 (20:38:02.976Z), L76 (20:40:03.019Z),
  L83 (20:42:03.037Z) — three firings spanning >5 min past the clear; pane showed `O2FIRED` each time.
- Session id before: `b759ffe7-befa-41d9-bbf8-c7d0da505914`; after: `64275c5e-0185-495d-82a4-2c144a9ed857`.

**Design impact.** On `SessionEnd reason=="clear"` the mirror must be renamed (e.g. `pending-clear-<cwd hash>.json`)
and adopted by the immediately following `SessionStart source=="clear"` (observed 250 ms later, same cwd) —
otherwise the mirror stays keyed to the dead id and the new session's status line shows nothing. Nothing else
in the table changes: `SessionStart clear` correctly does not drop jobs.

## O3 — subagents have the Cron tools; hooks fire with the parent's session_id

**Verdict.** Subagents have `CronCreate`, `CronDelete`, `CronList` (and `Monitor`) but **not**
`ScheduleWakeup` (nor `Workflow`). Their cron calls fire PostToolUse hooks whose `session_id` and
`transcript_path` are the **parent's**, plus a new `agent_id` field. A subagent-created job shows in the
parent's `CronList` and the parent can delete it. **No design change needed** — the mirror keyed on
`session_id` already lands subagent jobs in the parent's mirror.

**Evidence.** Headless run `claude -p --setting-sources project --settings /tmp/task59-oq/hooks-o3.json`
(session `58671345…`, result `/tmp/task59-oq/o3-result.json`):
- Subagent `a909e8c6a740f6861` probed its own tool list (ToolSearch): CronCreate/CronDelete/CronList/Monitor
  returned; ScheduleWakeup and Workflow did not (`subagents/agent-a909e8c6a740f6861.jsonl` L16–L17, L34).
- Its `CronList` → `"No scheduled jobs."`; `CronCreate {"cron":"* * * * *","prompt":"O3-PROBE","recurring":false}`
  → `{"id":"68b37ab9","humanSchedule":"Every minute","recurring":false,"durable":false,"nextFireAt":1796934720000}`
  (hooklog o3.jsonl L2/L3, with `"agent_id":"a909e8c6a740f6861"`, `"agent_type":"general-purpose"`,
  `session_id` = parent `58671345…`, `transcript_path` = parent transcript).
- Parent `CronList` (o3.jsonl L5) shows `68b37ab9`; parent `CronDelete` → `{"id":"68b37ab9"}` (L6).
- Mining: 7216 subagent transcripts, **zero** Cron*/ScheduleWakeup tool_use records (`/tmp/task59-oq/mine_o3.txt`).

## Hook events around `/clear` (in order)

1. `SessionEnd` `{"reason": "clear", "session_id": "b759ffe7…"}` (20:37:18.075)
2. `SessionStart` `{"source": "clear", "session_id": "64275c5e…"}` (20:37:18.322) — nothing else fires.

## SessionEnd / SessionStart payloads seen (verbatim values)

- `SessionStart.source`: `"startup"` (headless, interactive), `"clear"` (after /clear). Interactive one also
  carries `"model": "zai-glm-5.3[1m]"`.
- `SessionEnd.reason`: `"other"` (headless `-p` exit), `"clear"` (/clear), `"prompt_input_exit"` (both
  interactive `/exit`). The /exit confirmation dialog itself listed the cron as background work that exit
  stops: *"The following will stop when you exit: scheduled task · every 2 minutes · O2-PROBE: …"*.

## F2 re-check on 2.1.341

Shapes identical to the F2 table, now including a **live-captured** ScheduleWakeup response:
- `CronCreate` one-shot resp `{id, humanSchedule, recurring:false, durable:false, nextFireAt}`;
  recurring resp adds `maxAgeMs: 2592000000` (30 d). `CronDelete` → `{id}`. `CronList` → `{jobs:[{id,cron,humanSchedule,prompt,durable,nextFireAt,recurring?}]}`, `recurring` **absent on one-shots**, `recurring:true` present on recurring, no `maxAgeMs`. `ScheduleWakeup` → `{scheduledFor, clampedDelaySeconds, wasClamped}`. All times epoch ms.
- Subagent-tool payloads additionally carry `agent_id`, `agent_type`, `prompt_id`, `permission_mode`,
  `effort`, `duration_ms` (parent-side `Agent` calls carry these minus `agent_id`).

## Anomalies / deviations from F1–F6

- `nextFireAt` arrived as a **float with fractional ms** (`1796934962183.5159`) in both CronCreate and
  CronList responses (F2 table shows integers). Harmless after `/1000`, but the parser should accept floats.
- `ScheduleWakeup` said `wasClamped:false, clampedDelaySeconds:60` yet `scheduledFor` was **rounded up to
  the minute boundary** (call 20:39:28Z + 60 s → 20:41:00Z, "in 92s"; +150 s → 20:42:00Z, "in 152s"). The
  structured fields understate the real delay; the human text is accurate.
- `ScheduleWakeup` firing `scheduledTaskId` (`bacb9244`) is again an internal id never exposed by the tool —
  F3's match-by-time rule confirmed.
- F3 confirmed: recurring cron firing = `wakeupSource:"schedule_wakeup"` + `scheduledTaskId` == job id;
  wakeup firing = `wakeupSource:"loop_wakeup"`.
- New SessionEnd reason `"prompt_input_exit"` on interactive exit (mirror deletion proceeds normally).
- No TUI line "Next wakeup scheduled for …" remained visible in the pane after the calls (tool result text
  is quoted from the transcript instead); the pane did show "Claude resuming /loop wakeup" at fire time.

## What did not work

- First `tmux capture-pane` right after launching a session returns empty until the TUI paints (~15 s) —
  resolved by waiting for the hooklog `SessionStart` line.
- The O3 headless run warned "Ignoring 6 permissions.allow entries … workspace has not been trusted" (trust
  was only accepted later, interactively). The experiment was unaffected: all cron/Agent calls succeeded and
  hooks fired; no permission dialog blocked anything.
- Pane-capture files for the final exit states couldn't be saved (sessions self-terminated on `/exit`
  before `capture-pane` ran); the exit dialog text and reasons are quoted from the live captures in this
  transcript of the run and from hooklog.

## Cleanup

- `tmux kill-session t59oq-o2` / `t59oq-o1` (they had already exited on `/exit`): **0 `t59oq-*` sessions remain**.
- No scratch `claude` process left (`pgrep -f 'claude --setting-sources'` matches only the checking shell
  itself; no process has cwd `/tmp/task59-oq`). The session-only jobs (`0950fb4d`, wakeups) died with their
  sessions; the O3 probe job `68b37ab9` was deleted by the parent during the run.
- Nothing under the repo was modified except this report; no git state commands were run.

## O2b — follow-up (2026-12-11)

Same rules; new interactive session `t59oq-o2b` (`claude --setting-sources project` in the scratch project,
whose `.claude/settings.json` now also carries a `statusLine` probe `python3 /tmp/task59-oq/sllog.py`,
`refreshInterval` 30, logging stdin verbatim to `/tmp/task59-oq/hooklog/statusline.jsonl`). One shared run
for questions 1+2: first `/loop` turn called `CronCreate` one-shot (20:54:45Z) then `ScheduleWakeup`
(20:54:51Z), then ended; `/clear` sent 20:55:15Z — 45 s before the one-shot was due, 2 m 45 s before the
wakeup. Session `171bca12…` → `2e3215dd…`.

**1. Does a pending ScheduleWakeup survive `/clear`? — Yes.**
**Verdict.** The pending wakeup survived `/clear` and fired 2 m 45 s later in the NEW session's transcript,
still tagged `loop_wakeup`, with the SAME internal id that `CronList` had exposed. The pending `wakeup` must
be **carried over** to the new session id by the rename/adopt rule, not dropped.
**Evidence.** `ScheduleWakeup {delaySeconds:180, reason:"O2B-WAKE", prompt:"O2B-WAKE-PROMPT"}` →
`{"scheduledFor":1796936280000,"clampedDelaySeconds":180,"wasClamped":false}` (hooklog scratch.jsonl L20).
Hook events around `/clear` (scratch.jsonl L21/L22): `SessionEnd reason=clear sid=171bca12` (20:55:15.165),
then `SessionStart source=clear sid=2e3215dd` (20:55:15.292). Firing in the NEW transcript
`2e3215dd-70ee-41d7-aab4-d7ea34f40622.jsonl` **L65**: `{"type":"user","timestamp":"2026-12-10T20:58:00.113Z",
"turnOrigin":"scheduled","isMeta":true,"wakeupSource":"loop_wakeup","scheduledTaskId":"2f23d691"}` carrying
`O2B-WAKE-PROMPT`; pane: `∷ Claude resuming /loop wakeup (Dec 11 12:58am)` — the /loop framing survives too.
**New fact:** a `/loop` wakeup is implemented as a **session-only cron job** — post-clear `CronList`
(scratch.jsonl L23, 20:55:53) returned `{id:"2f23d691", cron:"58 0 * * *", humanSchedule:"Every day at
12:58 AM", prompt:"O2B-WAKE-PROMPT", durable:false, nextFireAt:1796936280000}` — i.e. the wakeup's
`scheduledTaskId` IS a CronList-visible job id, and its fire time is encoded as a daily cron.
**Design impact.** On `SessionEnd clear` the mirror must carry `wakeup` over with the crons (drop nothing).
Also guard against double-counting: a pending wakeup appears both as the `wakeup` object (from the
ScheduleWakeup payload) and as a job in any later `CronList` — reconcile should not add it as a `cron`
when `wakeup.fire_at`/label already cover it (match on `nextFireAt == fire_at*1000`).

**2. Does a one-shot cron survive `/clear`? — Yes.**
**Verdict.** The one-shot survived `/clear` with id unchanged, appeared in the post-clear `CronList`, and
fired in the NEW transcript with `scheduledTaskId` equal to its id.
**Evidence.** `CronCreate {cron:"56 0 11 12 *", prompt:"O2B-ONESHOT: …", recurring:false}` →
`{"id":"852c5a9e","recurring":false,"durable":false,"nextFireAt":1796936160000}` (scratch.jsonl L19).
Post-clear `CronList` (L23) still lists `852c5a9e`, same id, same `nextFireAt`. Firing in
`2e3215dd…jsonl` **L57**: `{"timestamp":"2026-12-10T20:56:01.018Z","turnOrigin":"scheduled","isMeta":true,
"wakeupSource":"schedule_wakeup","scheduledTaskId":"852c5a9e"}`. After BOTH firings a later `CronList`
(20:58:35, scratch.jsonl L24) returned `{"jobs":[]}` — each auto-deleted after firing (the wakeup-cron
behaves one-shot despite its daily-looking cron). No further firings through 21:01:20 (6 m 05 s past the
clear; exactly 2 scheduled records in the new transcript).
**Design impact.** Confirms the O2 branch: crons AND wakeup all ride the rename/adopt; the F5 auto-delete
behaviour also holds for the wakeup job.

**3. What does the status line receive after `/clear`? — the NEW session id, immediately.**
**Verdict.** The status line is re-invoked at the same second as the `/clear` with the NEW session's
`session_id` and `transcript_path`; the post-clear id is the new session id.
**Evidence.** `/tmp/task59-oq/hooklog/statusline.jsonl` (33 invocations): entries 1–18 (20:50:19–20:55:15)
`session_id=171bca12…`, `transcript_path=…171bca12….jsonl`; entry 19 at **20:55:15** (the clear's second)
`session_id=2e3215dd…`, `transcript_path=…2e3215dd….jsonl`, and every entry after. No gap in invocations.
**Design impact.** Once the mirror is adopted under the new key at `SessionStart clear`, the status line
sees it on the very next refresh; no extra plumbing needed.

**Cleanup (O2b).** `t59oq-o2b` exited via `/exit` (SessionEnd `prompt_input_exit`, 21:01:21Z); 0 `t59oq-*`
tmux sessions remain and no stray scratch `claude` process is left. The two probe jobs had already
auto-deleted; nothing was written outside `/tmp/task59-oq/` and this report section.
