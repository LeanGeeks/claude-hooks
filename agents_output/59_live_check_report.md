# Task 59 — live rollout check: pending timers in the status line

**Date:** 2026-12-11, 00:15–00:39 UTC (local 04:15–04:39, UTC+4) · **Claude Code:** 2.1.345 · **model in scratch sessions:** zai-glm-5.3[1m]
**Installed under test:** `~/.claude/statusline/statusline.py`, `~/.claude/hooks/timers_hook.py`, the three entries in `~/.claude/settings.json` (read-only throughout; all wiring exercised via copies in `/tmp/task59-oq/scratch/.claude/settings.json`, sessions launched with `claude --setting-sources project` so no user-level hooks loaded).
**Evidence files:** render log `/tmp/task59-oq/live/statusline.jsonl` (every status-line render, 104 lines, 0 stderr), hook log `/tmp/task59-oq/hooklog/scratch.jsonl` L26–L49 (this run), transcripts under `~/.claude/projects/-tmp-task59-oq-scratch/`, mirror files observed in `~/.claude/timers/` (never hand-written).

## Summary

| Check | Verdict |
|---|---|
| A. One-shot appears, disappears after firing | **PASS** |
| B. Several timers: count, soonest first | **PASS** (second attempt; see "What did not work") |
| C. CronDelete removes a timer | **PASS** |
| D. CronList does not lose or double-count | **PASS** |
| E. ScheduleWakeup in /loop, no double count | **PASS** |
| F. /clear keeps the timers | **PASS** |
| G. Restart clears the segment | **PASS** |
| H. Overdue while busy shows `due` (F4) | **PASS** |
| I. Housekeeping | **PASS** |

## A. One-shot appears, then disappears after firing — PASS

Session `t59live-a` = `2cefc219-1b69-4f57-ad3c-e13e7e120bd4` (hooklog L26, startup 00:15:32.8Z).
`CronCreate {cron:"18 04 11 12 *", prompt:"T59LIVE-ONESHOT: reply with the single word ONESHOTFIRED and nothing else", recurring:false}` at 00:16:55.96Z (hooklog L27) → `{id:"17829410", nextFireAt:1796948280000}` (00:18:00Z). The model echoed the raw response in its reply (pane, 00:17).
- Mirror `~/.claude/timers/78c6f2b3086c491c.json` written 00:16:55.97Z: one cron, `next_fire_at:1796948280.0`, label = first 60 chars of the prompt, `wakeup:null`.
- Render 1796948216.5 (00:16:56.5, **0.5 s** after the mirror write): `⏰ 04:18 "T59LIVE-ONESHOT: reply …"`. (Label is 23 chars + `…` per decision I4 — see Anomalies 1.)
- Firing record, transcript L59: `{type:"user", turnOrigin:"scheduled", isMeta:true, wakeupSource:"schedule_wakeup", scheduledTaskId:"17829410", timestamp:"00:18:00.973Z"}`; pane `∷ Running scheduled task (Dec 11 4:18am)` → reply `ONESHOTFIRED`.
- Last render with ⏰ 00:17:33.2; first render after firing 1796948283.2 (00:18:03.2, 2.3 s later): **no ⏰ segment**. Mirror file itself stays until SessionEnd (by design; pruned in-memory by `scheduledTaskId`).
- Replicated with a second one-shot `b2d3b4f7` (04:22): fired 00:22:01.023Z (L151), render 00:22:03.2 already without ⏰.

## B. Several timers: count and soonest first — PASS

Same session. `CronCreate {"22 04 11 12 *", T59LIVE-ONESHOT2, false}` → `{id:"b2d3b4f7", nextFireAt:…8520000 (04:22)}` at 00:19:46.87Z and `CronCreate {"*/4 * * * *", T59LIVE-RECUR, true}` → `{id:"ad52ca97", nextFireAt:1796948481245.3455 (float ms, 04:21:21 local), maxAgeMs:2592000000}` at 00:19:46.98Z (hooklog L28/L29).
- Mirror now holds 3 crons (the fired `17829410` is still there — the hook is not told about firings).
- Render 1796948387.5 (0.5 s later): `⏰ 2 · next 04:21 "T59LIVE-RECUR: reply wi…"` — count 2 (fired one-shot correctly pruned in display only), soonest timer's time and label shown (04:21 < 04:22). Exactly the §B5 "several" form.

## C. CronDelete removes a timer — PASS

`CronDelete {id:"ad52ca97"}` at 00:20:52.79Z (hooklog L30) → `{id:"ad52ca97"}`. Render 1796948453.3 (**0.5 s** later) drops to the single-timer form `⏰ 04:22 "T59LIVE-ONESHOT2: reply…"`.

## D. CronList does not lose or double-count — PASS

With the 04:22 one-shot pending: `CronList` at 00:21:32.87Z (hooklog L31) → raw `{"jobs":[{id:"b2d3b4f7", cron:"22 04 11 12 *", humanSchedule:"22 04 11 12 *", prompt:"T59LIVE-ONESHOT2: …", durable:false, nextFireAt:1796948520000}]}` (`recurring` absent = one-shot, per F2). Model printed it verbatim (pane 00:21).
- Mirror after reconcile (updated_at 00:21:32.87): exactly one cron `b2d3b4f7` — the stale fired `17829410` was dropped, nothing added, `recurring:false` correctly inferred from the missing field.
- Renders 00:21:33.4 and 00:21:41.1: same `⏰ 04:22 "T59LIVE-ONESHOT2: reply…"` on screen — no loss, no double count.

## E. ScheduleWakeup in a /loop, and no double count — PASS

Fresh session `t59live-b` = `bac633d7-…` (hooklog L33). `/loop` in dynamic mode with the prescribed task text; first turn called `ScheduleWakeup {delaySeconds:120, reason:"Task 59 live check wakeup", prompt:"T59LIVE-WAKE-PROMPT"}` at 00:23:48.70Z (hooklog L34) → `{scheduledFor:1796948760000 (00:26:00Z), clampedDelaySeconds:120, wasClamped:false}` — rounded up to the minute as F10 says (call +120 s = 00:25:48.7).
- Mirror `504ab14981727763.json`: `wakeup:{fire_at:1796948760.0, set_at:…, label:"Task 59 live check wakeup"}`, `crons:[]` — `scheduledFor` used verbatim, not now+120.
- Render 1796948629.3 (0.6 s later): `⏰ 04:26 "Task 59 live check wake…"`.
- User message "Call CronList once and print the raw result, then stop." → `CronList` 00:24:39.16Z (L35) returned exactly the wakeup's own job: `{id:"2d658709", cron:"26 4 * * *", humanSchedule:"Every day at 4:26 AM", prompt:"T59LIVE-WAKE-PROMPT", nextFireAt:1796948760000}`. Reconcile skipped it (nextFireAt == fire_at, unknown id): mirror `crons` stayed `[]`. Renders after (00:24:39.6 … 00:25:04.7): still **exactly one** timer — no double count.
- Firing record, transcript L74: `{turnOrigin:"scheduled", isMeta:true, wakeupSource:"loop_wakeup", scheduledTaskId:"2d658709", timestamp:"00:26:00.711Z"}`, content `T59LIVE-WAKE-PROMPT`; tick reply at L77 = `TICK`, no tool calls. Render 1796948764.5 (00:26:04.5, 3.8 s after firing): **no ⏰ segment**.

## F. /clear keeps the timers — PASS

Session `t59live-c` = `0944dee8-…` (L37). `CronCreate {"*/5 * * * *", "T59LIVE-CLEAR", true}` → `{id:"3d77a845", nextFireAt:1796949212383 (04:33:32 local)}` at 00:28:47.45Z (L38); render 00:28:48.1: `⏰ 04:33 "T59LIVE-CLEAR"`.
`/clear` typed 00:29:17.7Z:
- Transient park **caught by a 5 ms poller**: `~/.claude/timers/pending-clear-bc83c2e6ad858dbe.json` at 00:29:17.786, body = the mirror plus `"pending_clear_at":1796948957.78`; `bc83c2e6ad858dbe` = sha256("/tmp/task59-oq/scratch")[:16].
- Hooklog L39/L40: `SessionEnd reason=clear` (old id) 00:29:17.766 → `SessionStart source=clear` (new id `0e7549dc-…`) 00:29:17.888 — 122 ms apart.
- After: park file **gone**; mirror lives under the NEW key `ec8b761c4cd1d5f7.json` with `session_id` = new id, same job `3d77a845`, `created_at` preserved from before the clear.
- Renders: last old-id render 00:29:18.0 (no ⏰ — mirror already parked); first new-id render 1796948958.4 (00:29:18.4): `⏰ 04:33 "T59LIVE-CLEAR"` — the segment survives the clear with no visible gap.
- Cleanup: post-clear `CronList` (L41, 00:30:19.5) still returned `3d77a845`; `CronDelete` (L42, 00:30:34.72); render 00:30:35.2 without ⏰; mirror file deleted (empty crons + no wakeup → file removed).

## G. Restart clears the segment — PASS

Same session (id `0e7549dc-…` after the clear): `CronCreate {"36 04 11 12 *", "T59LIVE-RESTART", false}` → `{id:"ed2f3669", nextFireAt:…9360000 (04:36)}` at 00:31:24.94Z (L43); render `⏰ 04:36 "T59LIVE-RESTART"`.
`/exit` raised the confirmation dialog (`scheduled task · runs once in 4m · T59LIVE-RESTART`; chose "1. Exit and stop tasks"). `SessionEnd prompt_input_exit` 00:32:02.82Z (L44); mirror file **gone** (`~/.claude/timers/` = only `.lock`).
`claude --setting-sources project -r` (tmux `t59live-c2`) opened the session picker (several sessions exist in this cwd); resumed the top entry = the just-exited session. `SessionStart source=resume`, same id, 00:33:25.08Z (L45). First render 1796949205.3 (0.2 s later): **no ⏰ segment**; pane shows `∷ Stopped scheduled task: T59LIVE-RESTART` (the engine itself killed the job at exit). Exited cleanly (L46).

## H. Overdue while busy shows `due` (F4) — PASS (best effort, first try followed the script)

Session `t59live-d` = `965d7e4f-…` (L47). One turn: `CronCreate {"37 04 11 12 *", "T59LIVE-BUSY", false}` → `{id:"469eae0a", nextFireAt:1796949420000 (00:37:00Z)}` at 00:35:23.93Z (L48), then `Bash python3 -c "import time; time.sleep(150)"` in the same turn (transcript: CronCreate 00:35:13.7, Bash 00:35:27.3 — exact command matched the allow rule, auto-allowed). The turn ended 00:38:10.55 (`DONE`), so the timer was overdue while busy from 00:37:00 to 00:38:10.
- Renders before due (00:35:24 … 00:36:59): `⏰ 04:37 "T59LIVE-BUSY"`.
- Renders while overdue and busy: 1796949449.0 (00:37:29) and 1796949479.0 (00:37:59): **`⏰ due "T59LIVE-BUSY"`** (F4: cannot fire mid-query, shown as due).
- Turn end → firing immediately, transcript L68: `{turnOrigin:"scheduled", wakeupSource:"schedule_wakeup", scheduledTaskId:"469eae0a", timestamp:"00:38:10.627Z"}`; render 1796949491.2 (0.6 s later): **no ⏰ segment**.

## Anomalies

1. **Label truncation is 23 chars + `…`** (decision I4), so the rendered fragments are shorter than the sample strings in the checklist wording: `⏰ 04:18 "T59LIVE-ONESHOT: reply …"`, `⏰ 04:26 "Task 59 live check wake…"`. Matches I4 and §B5's normative sentence; not a defect, just noting the checklist samples were written pre-I4.
2. **Recurring nextFireAt is not minute-aligned** in this build: `*/4` → 04:21:21.245, `*/5` → 04:33:32.383 (epoch-ms floats, F10 shape). The display shows the floor minute (04:21/04:33), which slightly understates the real fire time for recurring jobs. Engine behaviour; the mirror records the exact float.
3. **A fired one-shot stays in the mirror** until the next CronList reconcile or SessionEnd deletes it (seen in B: mirror had 3 crons, display showed 2). This is the designed split (hook = only writer, status line prunes in memory from the transcript); no wrong display was observed.
4. **Render cadence is far better than 30 s in practice**: the TUI re-invokes the status line on activity (bursts of 2–3 renders/s during turns, ~30 s idle cadence). Every transition (create, delete, list, clear, fire) was reflected within ≤ 3.8 s, most within 0.6 s.
5. **/loop TUI artifact (not ours):** after my CronList prompt, session B's input box showed a paraphrased queued draft "Call CronList again and print the raw result" ("Press up to edit queued messages" in D). It was never submitted — no user record, no tool calls after the tick. Looks like the /loop queued-input echo; unrelated to the timers feature.
6. No stderr from the installed status line in 104 wrapper invocations (0 `err` fields in the render log); no `CLAUDE_HOOK_DEBUG` path needed.

## What did not work

- **My first check-B send had a typo** (`* /4 * * * *`, six fields). `CronCreate` rejected it: `Invalid cron expression … Expected 5 fields`; no PostToolUse payload reached the hook (verified: no such entry in scratch.jsonl), so no mirror pollution. I redid B with a fresh one-shot + recurring pair.
- **Timing forced the B redo anyway:** the check-A one-shot (2 min out) fired before the recurring create landed (model turn latency ~40 s). B was verified with a second pair instead — same expectation, still "a one-shot pending + a recurring".
- **Prompt sent before the TUI accepted input** (session D, first send at 00:34:50 vs SessionStart 00:34:48.5): it looked lost but had been queued and did submit; my duplicate resend stayed an unsubmitted draft. Operational note for future live checks: wait for the first render before typing.
- The `-r` resume opened a session picker because several sessions exist in the scratch cwd; "resume" means the selected entry (top = most recent). No impact on the check.

## Cleanup (I)

- `tmux ls`: **0 `t59live-*` sessions** (a, b, c, c2, d all exited via `/exit`); `pgrep -f 'claude --setting-sources'` → no stray process.
- `~/.claude/timers/`: exactly `.lock` (mtime 23:23Z, predates this run) — no mirror, no `pending-clear-*` from my sessions. At the run's start the directory held only `.lock` too, so every other file seen during the run (`78c6f2b3086c491c.json`, `504ab14981727763.json`, `0d5ebbf0e8cb4e18.json`, `ec8b761c4cd1d5f7.json`, the park file) was created and removed by the installed hook itself; I wrote nothing there by hand.
- All session-only jobs died with their sessions (`17829410`, `b2d3b4f7` fired; `ad52ca97`, `3d77a845` deleted in-session; `2d658709` fired; `ed2f3669` stopped at exit; `469eae0a` fired).
- Nothing else under `~/.claude` was touched (read-only; the wrapper only ran the installed status line). The repo is untouched except this report; no git commands were run. Scratch artifacts live under `/tmp/task59-oq/live/` (`slwrap.py`, `statusline.jsonl`, `pane-b-tick.txt`).
