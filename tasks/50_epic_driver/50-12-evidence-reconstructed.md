# 50-12: evidence reconstructed from logs (run `epic-rig50`, enabled 2026-11-23 06:45:06Z)

Reconstructed 2026-11-27 (~14:30–15:00Z) by an agent, **read-only**. Nothing was enabled, ticked, marked, attached
or edited. The only file written is this one. It is a draft for the operator's sign-off in
[50-12-signoff-evidence.md](./50-12-signoff-evidence.md), which is unchanged.

Times are UTC. The tick log, the state and the events use `Z`. File mtimes, the journal and tmux use local time
(+04); those are converted, with the local value in parentheses where it is quoted. Each claim is tagged **[checked:
how]** or **[inferred]**.

Sources:

| Source | Location |
|---|---|
| Run state | `~/.local/state/epic-driver/epic-rig50/` (`state.json`, `logs/tick.log` 656 passes, `logs/notify.log` 10 lines, `logs/checks/*`, `events/E-1..E-215`, `handoffs/driver-g1..g4.md`, `reports/`) |
| amux handles | `~/.amux/spawn/*rig50*.json` and `.lifecycle.jsonl` |
| Driven transcripts | `~/.claude/projects/-home-anton-epic50-rig-ws/*.jsonl` (g1 `522b3fa3`, g2 `cedf016f`, g3 `4bb64406`, g4 `2432dbcf`, g5 `1c9bb969`) and `…-worktrees-rig50-toy-worker/` (implementer `9dfa41b8`, reviewer `c059d24e`) |
| Lead's 11-23 session | `~/.claude/projects/-data-sync-work-activecdn-acdn-workspace/d47960bb-….jsonl`: the commands it ran and its tool outputs |
| Lead's notes | `agents_output/50-12_live_log.md` |
| System | `journalctl --user` and `-k`, `systemd-inhibit --list`, `loginctl`, `/proc/<pid>/{cgroup,environ}`, `tmux ls` / `list-clients` / `capture-pane -p`, git |

## Summary

| # | Check | Verdict | Remaining | Needs |
|---|---|---|---|---|
| 1 | Reboot, login, no terminal | **NOT RUN** | The whole reboot path. The `go`/`cargo` part would **fail today** (defect D-1). | Operator physically present (reboot, disk unlock, login) |
| 2 | No suspend over 8 h idle | **PARTIAL** | A real hands-off window of 8 h or more. No idle-suspend attempt was ever logged after `enable`. | Operator away from the machine; an agent collects the evidence afterwards |
| 3 | Server outlives its terminal | **PARTIAL** | Log out and back in. | Operator physically present |
| 4 | Attach | **PROVEN** | Optional: a literal re-run with `amux-spawn a` and `Ctrl-b d`. | (Operator at a terminal, if re-run) |
| 5 | Kill a worker's pane | **PROVEN** | None (the memory evidence is weak, see the section). | — |
| 6 | Forced rotate | **PROVEN** | None. | — |
| 7 | Deferred while text is in the input line | **PROVEN** | Optional: the literal "attach, type, detach" variant. | (Operator at a terminal, if re-run) |
| 8 | Question through the relay | **PARTIAL** | A second question, withdrawn. | Agent; operator glance at Telegram optional |
| 9 | Never-seen worktree | **PARTIAL** | A fresh worktree of an **untrusted** repo, with the state root trusted (D-2). | Agent observes; operator answers only if a dialog appears |
| 10 | Toy ledger end to end | **PROVEN** | None. | — |
| 11 | Alarms reach Telegram | **PARTIAL** | The Telegram side; the 4-hourly repeat suppression was exercised only vacuously (D-3). | Operator glance at Telegram; an agent for a long live alarm |
| 12 | Liveness by hand | **PARTIAL** | Timer stopped 30 min, then a forced tick error. | Agent |
| 13 | Startup dialog | **PARTIAL** | The **listed** case (Code Mode opt-in). | Agent, with lead approval to edit `profiles.toml` |

---

## Check 1: reboot, then login, no terminal opened (P0-6). **NOT RUN**

**Not run.** There has been no reboot since the rig was built.
- `journalctl --list-boots`: current boot `c10eaab6…` started Sat 2026-11-14 14:42:07 (+04). **[checked]**
- `uptime -s` gives 2026-11-14 14:40:23. **[checked]**
- `state.json` `clock.boot_id` is `c10eaab6-1ca7-45cb-b3eb-57a77fcd3404` (the same boot). **[checked]**

Sub-items already shown without a reboot (they do **not** substitute for the reboot path):
- **The timer fires.** `journalctl --user -u claude-epic-driver.service` has 624 "Finished … one tick" runs since 11-23. The first timer pass was 06:50:00Z (10:50 local). **[checked]**
- **The tmux server's cgroup.** `cat /proc/16651/cgroup` gives `…/app.slice/epic-driver-tmux.scope`. `epic-driver status` says "tmux server 16651 in epic-driver-tmux.scope". **[checked]**
- **A tick-spawned session is alive 15 min later.** Yes, by days: g2 lived 07:33Z 11-23 → 23:30Z 11-24, g3 1d16h, g4 22h. These are the `tmux-spawn-*.scope` "Consumed … over 1d 15h 56min / 1d 16h 9min" journal lines. **[checked]**
- **Resume in place on the same model.** This happened twice, both without a reboot:
  - The worker, check 5.
  - Driver g4, after its pane died unplanned at 13:37:30Z on 11-27 (amux lifecycle `session_end` seq 89). The tick resumed it in place at 13:50:26Z with E-212 `kinds: [resume, step_due]`, same session id `2432dbcf…`.
  - In g4's resumed turn, every assistant entry is `claude-sonnet-5-5` and the handle says `model: sonnet`, `effort: medium`. There is no `model_mismatch` in `notify.log`.
  - The context continued: 87,053 tokens before the death, 89,748 on the first resumed turn. A fresh session starts at about 30K.
  - **[checked: lifecycle jsonl, E-212.md, transcript usage]**
- **ssh with a sane PATH: only from a forced tick, not the timer.**
  - `logs/checks/ssh-reach.log`: `--- 2026-11-23T06:46:29Z check rc=0 duration=3.6s`, `host=user@h02.activecdn.net PATH=/usr/local/cuda/bin:…:/home/anton/.cargo/bin:/usr/local/go/bin:…`, `ssh ok`. **[checked]**
  - That was pass 2 at 06:46:19Z, the lead's `epic-driver tick` from its own shell (lead transcript 06:46:17Z). It ran before the first timer pass. **[checked]**
  - The check PATH under the timer is designed to come from `env_snapshot.json` (keys `LANG LC_ALL NVM_* PATH`; `check_env(…, snap, …)` in the lib). **[inferred from code]**
  - `SSH_AUTH_SOCK` is not in the snapshot by design. It is present in the systemd user manager's environment now (`systemctl --user show-environment`; checked for presence only). **[checked]** After a login with no terminal it should be there again, because GNOME imports it. **[inferred]**
- **`go version && cargo --version` inside a tick-spawned pane would fail now** (defect **D-1**, below).
  - g5 (pane pid 1128325, `claude --model sonnet --effort medium …`) runs with `PATH=/home/anton/.local/bin:/usr/local/bin:/usr/bin:/bin`.
  - Its Claude shell snapshot `~/.claude/shell-snapshots/snapshot-bash-1795790448531-5onnwq.sh` (14:40:48Z) has `export PATH=/home/anton/.local/bin:/usr/local/bin:/usr/bin:/bin` (line 177).
  - `go` is `/usr/local/go/bin/go` and `cargo` is `~/.cargo/bin/cargo`; neither directory is on that PATH.
  - **[checked: /proc/1128325/environ, PATH key only; ls]**

**What remains: the whole check, operator physically present.**
1. With the driver on and a step in flight, the operator reboots, unlocks the disk and logs in without opening a terminal.
2. An agent, or the operator from another device, then collects the runbook evidence.
3. An agent can do `epic-driver mark ssh-reach reset` beforehand, with lead permission.

Fix D-1 first, or the M2 part fails. Without a reboot, an agent can already show ssh and PATH under the timer: `mark ssh-reach reset`, then wait for a `:x0` timer pass (no forced tick) and read `ssh-reach.log`.

## Check 2: no suspend during 8 h idle. **PARTIAL**

Shown:
- **The lock is held for the whole run.**
  - `claude-epic-driver-inhibit.service` has been "active (running) since Mon 2026-11-23 10:45:07 +04" (06:45:07Z), Main PID 147076, one invocation. There is one "Started" line in its journal and no stop.
  - `systemd-inhibit --list` shows `claude-epic-driver 1000 anton 147076 systemd-inhibit sleep:idle … epic driver is on … block`.
  - **[checked]**
- **No suspend.**
  - No `PM: suspend` or suspend-entry line in `journalctl -k` or the system journal since 11-23 (the kernel journal for that period has 1647 lines, so it is present).
  - Uptime and boot are unchanged since 11-14.
  - **[checked]**
- **Ticks continued.** Over all 656 passes in `tick.log` (06:45:33Z 11-23 → 14:50:01Z 11-27), no gap between consecutive passes exceeds 11 min. **[checked: python scan of tick.log]**

Not shown: **an 8 h idle window while logged in**, and so the lock was never tested by a real idle-suspend attempt.
- GNOME's policy is `sleep-inactive-ac-type='suspend'`, `sleep-inactive-ac-timeout=21600` (6 h), and 1800 s (30 min) on battery. **[checked: gsettings get]**
- On this boot, `gsd-power` logged exactly **one** blocked idle-suspend: `2026-11-23T06:22:11+04:00 gsd-power: Error calling suspend action: … BlockedByInhibitorLock`. That is 02:22Z, **before** `enable`. **[checked]**
- After `enable`, none was logged. That includes the battery windows 11-26 11:17–12:29Z and 11-27 10:58–12:10Z (upower history). **[checked]**
- The GNOME session reports no suspend/idle inhibitor (`org.gnome.SessionManager.IsInhibited 4/8` gives false; the only session inhibitor is gedit with flag 1, logout). **[checked]**
- So the 6 h AC idle threshold was most likely never reached after `enable`. **[inferred]**
- Caveat: `claude-hooks keep-awake` locks (`sleep:idle`) are also held whenever any Claude session is working. Three were held at the time of reading. The single blocked attempt cannot be attributed to the driver's lock. **[checked: inhibit list]**

**What remains:**
- One hands-off window of 8 h or more (overnight) with the driver on. Ideally no other Claude session is working, so the driver's lock is the only `sleep` block.
- This needs the operator *away*, not present.
- An agent can collect the evidence afterwards:
  - a `gsd-power … BlockedByInhibitorLock` line inside the window (positive proof of a blocked attempt);
  - no `PM: suspend`;
  - the tick-gap scan;
  - the inhibitor PID unchanged.

## Check 3: the tmux server outlives its terminal (review M1). **PARTIAL**

Shown:
- **Moved, not refused.** The lead's log quotes `enable`'s gate 7: "moved the tmux server (pid 16651) into epic-driver-tmux.scope". **[checked: 50-12_live_log.md; the lead's 06:45:12Z cgroup check]**
  - The status output at 06:45:26Z reads "tmux server 16651 in epic-driver-tmux.scope". **[checked: lead transcript tool output]**
  - Now: `/proc/16651/cgroup` gives `0::/user.slice/user-1000.slice/user@1000.service/app.slice/epic-driver-tmux.scope`. **[checked]**
- **The server's original terminal.** Server 16651 started Sat Nov 14 14:42:57 (+04) (`ps -o lstart`). It was in `ptyxis-spawn-59160369-4202-422a-92fd-c0cc0da3f7c4.scope` (started 14:42:32). **[checked: journal]**
  - That scope ended at **2026-11-23 10:45:05 +04 (06:45:05Z)**, at the moment of the move ("Consumed … over 1w 1d 6h 27min").
  - So the server was the last process in it. The terminal tab itself had already closed before `enable`, and the server had survived that inside the old scope. **[inferred]**
- **A driven session survives its client's terminal closing.**
  - The operator's attach terminal (the `ptyxis-spawn-fa889598…` scope, started about 06:47:29Z) held a tmux client on `/dev/pts/16`, attached to `ws-rig50-driver-g1`. The scope ended at 08:01:01Z (12:01:01 local, "over 1h 13min 32s").
  - g1 kept running until the tick reaped it on purpose at 08:10:14Z (check 6).
  - **[checked: journal scope lines, lead's `tmux list-clients` outputs]**

Not shown: **log out and back in.**
- `loginctl list-sessions`: graphical session 3 (seat0, tty2) has run since 2026-11-14 14:42:21 (+04). No logout has happened. **[checked]**
- `Linger=yes`. **[checked]**

**What remains:** a logout and a login by the operator (physically present). Afterwards `tmux ls` and `epic-driver status` must still show `ws-rig50-driver-g5` alive.

## Check 4: attach to a tick-spawned session. **PROVEN**

- **The attach.** The operator attached to `ws-rig50-driver-g1`, which the tick spawned in pass 1, to answer the workspace folder-trust dialog. His terminal scope started about 06:47:29Z, and he picked "Yes" (lead transcript 06:48:56Z: "I picked "yes""). **[checked]**
- **The session ran while attached.** The lead's `tmux list-clients` shows `/dev/pts/16: amux-ws-rig50-driver-g1 [173x44 xterm-256color] (attached,UTF-8)` at 07:38:41Z and 07:41:15Z, and `(attached,focused,UTF-8)` at 08:00:47Z. **[checked: lead tool outputs]**
  - g1 handled E-1, E-2, E-5, E-7, E-11 and E-13 meanwhile. Its lifecycle has turn_start/stop pairs 06:48–07:32Z. **[checked]**
- **The detach.** He detached by closing that terminal at 08:01:01Z, not with `Ctrl-b d`. The session was alive afterwards and was reaped by design at 08:10:14Z. **[checked: journal]**
- **The transcript persists.** `522b3fa3-….jsonl` (645,413 bytes) is on disk with every turn through the 07:32:56Z handoff turn. **[checked]**
- Which command attached (`amux-spawn a` or plain `tmux attach`) is not recorded. **[inferred: some tmux attach]**

Optional, operator at a terminal: a literal re-run, `amux-spawn a ws-rig50-driver-g5`, then `Ctrl-b d` with an empty input line, then `ls -l` the transcript.

## Check 5: kill a worker's pane (review B1). **PROVEN**

- **The kill.** At 07:03:13Z the lead ran `tmux kill-pane -t amux-rig50-toy-worker-rig50-implementer-toy-worker-g1`, then a tick. Status read `dead`. **[checked: lead transcript command]**
  - An earlier `kill-session -t rig50-…` at 07:00:30Z used the wrong name. **[checked]**
- **No resume without an event, which is correct.** At 07:04:04Z the lead queued R-1 (`epic-driver queue toy-worker --to implementer --file ~/epic50-rig/feedback/fb1.md`). **[checked]**
- **The resume.** E-8 `kinds: [resume, feedback]`, created 07:04:17Z. **[checked]**
  - The implementer's lifecycle shows the same `session_id 9dfa41b8-…` before (seq 1–2, 06:57Z) and after (seq 3–4, 07:04:23–38Z). **[checked]**
  - `state.json`: `resumed_at ["2026-11-23T07:04:17Z"]`, `launch_via: "resume"`, `model_check {ok: true, observed: "claude-sonnet-5-5", expected: "sonnet"}`. **[checked]**
  - The handle has `model: sonnet`, `effort: low`, `attempt: 2`. **[checked]**
  - There is no `model_mismatch` in `notify.log`. **[checked]**
- **The context was kept.** The transcript's usage goes from 42,978 tokens at the last pre-kill turn to 45,558 on the first resumed turn, so the earlier conversation was loaded. **[checked]**
  - Caveat: the "from memory" answer is weak evidence. The implementer's report `reports/toy-worker-implementation-8.md` discloses that it ran `cat toy/greeting.txt` before it read the instruction not to. **[checked]**

## Check 6: a forced rotate. **PROVEN**

- **Forced.**
  - At 07:11:29Z the lead set `roles.driver.cap` from 100000 to 40000 (the context was about 56K) and validated the ledger. At 07:12:15Z it ran `epic-driver mark recurring-note reset`. **[checked: lead commands]**
  - E-13 `kinds: [rotate]` was sent at 07:32:25Z. **[checked]**
  - `handoffs/driver-g1.md` was written (mtime 11:32 local = 07:32Z, 2656 bytes). **[checked]**
  - At the HANDOFF verdict, `ws-rig50-driver-g2` was spawned with E-14 `kinds: [handoff, step_due]` ("queued as E-12"). `tick.log`: `07:33:32Z outbox E-12 left (superseded) by E-14`. **[checked]**
  - g2 answered with `ADVANCED: recurring-note`. **[checked: live log]**
  - The cap was restored at 07:36:00Z. **[checked]**
- **Not reaped while attached.** g1 stayed parked from 07:33Z while pts/16 was attached to it (07:38:41, 07:41:15 and 08:00:47Z outputs). The client went away at 08:01:01Z. The next timer pass (36, 08:10:02Z, "1 op(s)") reaped it: its pane scope ended at 08:10:14Z ("over 1h 24min 20s", from about 06:45:54Z = g1's spawn). **[checked: journal, tick.log]**
  - **Correction to `50-12_live_log.md`:** it says the operator detached "about 08:45Z" and the next pass reaped g1. The journal shows detach 08:01:01Z and reap 08:10:14Z. That is still after the detach, so it is not a defect.
- **Three more natural rotations at cap 100000** (bonus):

  | Rotate | Rotate event | Handoff | New generation | Old gen reaped (pane scope end) |
  |---|---|---|---|---|
  | g2→g3 | E-89 at 23:10:26Z on 11-24 | `driver-g2.md` | E-90 | 23:30:17Z |
  | g3→g4 | E-167 at 15:10:26Z on 11-26 | `driver-g3.md` | E-168 | 15:30:13Z |
  | g4→g5 | E-214 at 14:30:11Z on 11-27 | `driver-g4.md` | E-215 (g5 spawned 14:40:26Z) | 14:50:12Z (pass 654) |

  - Each new generation's handoff event "queued as" the superseded step event. g5 handled E-213, which g4's handoff had flagged as unanswered. **[checked: events, handoffs, tick.log, journal, `tmux ls` now: only g5]**
  - The g1–g3 handles are gone from `~/.amux/spawn/`; their lifecycle files remain. **[checked]**

## Check 7: an event deferred while text sits in the input line (review M6). **PROVEN** (deviations noted)

- **(a) Attached.**
  - 07:09:52Z: `amux send ws-rig50-driver-g1 --keys h e l d ' ' t e x t`. A client (the operator, pts/16) was attached to g1 throughout 06:47:29–08:01:01Z. **[checked: lead command; attach inferred from the scope lifetime and three `list-clients` captures]**
  - The tick at 07:09:59Z deferred E-9 (live log: `queued (1 deferrals)`; the pane kept the text). **[checked: live log; lead command]**
  - 07:10:33Z: `amux send … --keys C-u` cleared the line. Then `tick.log` has `07:10:45Z outbox E-9 left (superseded) by E-11`, and E-11 says "queued as E-9 (recurring-note)". **[checked]**
- **(b) No client.**
  - At about 07:55Z the lead sent `held` into g2's input line (nobody attached to g2: the `list-clients` outputs show only g1). **[checked]**
  - E-15 was deferred in passes 30–33. Pass 32 (07:57:40Z) has `alarms +1`, and `notify.log` has `07:57:52Z alarm delivery_deferred:E-15 … message_id=9224`. **[checked]**
  - After the line was cleared: `08:00:26Z outbox E-15 left (completed)`. **[checked]**
- **Exactly once.** I counted the `EVENT/RESUME E-n` user lines in every driver transcript (g1…g5, about 200 events). There are **no duplicates**. E-9 and E-12 never appear (superseded); E-11 appears once in g1 and E-15 once in g2. **[checked: python scan]**
- **Deviations from the script:**
  - Text was injected with `amux send`, not typed by hand.
  - (b) was "text present, no client", not the literal "attach, type, detach leaving the text". The parser sees the same pane either way. **[inferred]**
  - The literal variant is optional and needs the operator at a terminal.

## Check 8: a question through the relay. **PARTIAL**

Shown:
- **The question.** The driver asked Q-001 (RIG-A1) with buttons, after E-2 `kinds: [approval_needed]` at 06:55:10Z. The relay message was 9208; `questions.md` has `## Q-001 — Approve RIG-A1 to run gated-step?  [resolved]`. **[checked]**
- **The answer reached the step.**
  - The listener journal has `10:55:42 (+04) PATCH …/v1/messages/9208 200 OK`, at 06:55:42Z (the live log: Approve tapped 06:55:41Z). **[checked]**
  - E-5 `kinds: [approval_needed, worker_settled, answer]` was sent at 06:58:58Z. **[checked]**
- **The grant.** `state.json` `grants.RIG-A1 {granted_at: 2026-11-23T06:59:17Z, question: Q-001, by: mark}`. Status: `Q-001 RIG-A1 resolved (granted 11-23 06:59)`. **[checked]**
- **The step ran.** gated-step's check gave rc 0 at 07:00:43Z and it went done. **[checked]**
- `due_not_started:gated-step` fired in the answer-to-grant window (06:58:59Z, message 9211). That is finding F-2, since fixed in 50-13; the fix has not been exercised live since. **[checked]**

Not run: **a second question, withdrawn.**

**What remains (agent):**
1. Have the driver ask one question with buttons, through `epic-driver queue` or a held-back approval.
2. Run `claude-questions --withdraw Q-n --reason test --workspace-dir ~/epic50-rig/ws`.
3. Confirm the status in `questions.md` and a `PATCH /v1/messages/<id>` in `journalctl --user -u claude-questions-listen`.

A glance at Telegram by the operator to see that it closed is optional.

## Check 9: a never-seen worktree (review m9). **PARTIAL**

What happened on 11-23:
- The implementer was spawned at 06:55:10Z into `…/worktrees/rig50-toy-worker`. At 06:55:44Z its pane showed Claude's trust dialog ("Accessing workspace: …/worktrees/rig50-toy-worker … ❯ No, exit / Yes, I trust this folder"), and the seed was stalled. **[checked: lead's `amux peek` output]**
- The tick typed nothing. **[checked: the pane was unchanged until the lead acted]**
- **No `startup_dialog` alarm for the worker was observed.**
  - The dialog came up inside pass 5 (06:55:00–22Z).
  - The lead answered it before the next pass: at 06:57:28Z, `amux send … --keys` selected "❯ Yes, I trust this folder", then Enter.
  - In g1's case the alarm fired one pass after the spawn. **[checked: notify.log has only `startup_dialog:ws-rig50-driver-g1`]**
- The operator's decision was "trust parent once". `~/.claude.json` `projects["/home/anton/.local/state/epic-driver"].hasTrustDialogAccepted = true` (backup taken). **[checked: current flags, read-only]**
  - The probe that "proved" inheritance used `~/.local/state/epic-driver/trust-probe/sub`, a plain directory, **not a git worktree**. **[checked: lead command 06:57:02Z]**
- **The Enter at 06:57:28Z wrote trust for the worker's main repo.** `~/.claude.json` now has `/home/anton/epic50-rig/repo hasTrustDialogAccepted=True`, and `~/.claude/projects/-home-anton-epic50-rig-repo/` was created at 10:57 local (06:57Z). **[checked]**
  - So any later worktree of this repo is covered by the repo's own trust. The 50-13 open point (does state-root trust cover a git worktree?) **is still unanswered** (D-2).

**What remains (agent; the operator only if a dialog appears):**
1. A worker step over a second scratch repo whose main checkout has never been trusted, its worktree under the trusted state root.
2. Observe with `tmux capture-pane -p` right after the spawn, and through at least one more pass.
3. If the dialog appears, expect a `startup_dialog` line in `notify.log` and nothing typed. Answering it is the operator's decision; recording it is what the check needs.

This needs a lead-approved ledger edit; `epic-driver queue|mark` is not allowed in this reconstruction.

## Check 10: the toy ledger end to end. **PROVEN**

- **Every step done.** `epic-driver status`: driver-hello, soak-watch, gated-step, toy-worker, ssh-reach and alarm-probe are `done`. recurring-note is at occurrence 196 or more and recurring, by design. **[checked]**
- **Each check re-ran before done.** In `logs/checks/<step>.log`, the last `rc=0` timestamp equals `state.json` `done_at` for every step: driver-hello 06:55:10, soak-watch 06:58:08, toy-worker 07:00:05, gated-step 07:00:43, alarm-probe 07:40:11; ssh-reach's check ran 06:46:29 and it went done at 06:46:33. All have `by: "check"`. **[checked]**
- **Verdicts.** They are in `state.json` `steps.*.last_verdict`, for example toy-worker `E-11 "ADVANCED: toy-worker 441fea485e231b0c15e7a12b252c109e78650d56; ADVANCED: recurring-note"`. `tick.log` has **no** verdict lines: `grep -ci verdict` gives 0, so the runbook's grep finds nothing (O-3). **[checked]**
- **The merge.** `git -C …/worktrees/integration/repo log --graph epic/rig50` shows `441fea4 Merge branch 'epic-step/rig50/toy-worker' into epic/rig50` over `7826bf3 toy-worker: add toy/greeting.txt` over `c48df11`. **[checked]**
  - `git -C ~/epic50-rig/repo merge-base --is-ancestor 441fea4… refs/heads/epic/rig50` gives rc 0. **[checked]**
  - `state.json` `sha_check {passed: true, status: pass, at: 06:59:54Z}`. **[checked]**
- **The primary checkout is untouched.** `git -C ~/epic50-rig/repo status -sb` gives `## main` (clean), and HEAD is `c48df118ebb70f79084b4777d0a27ecaca4b4f2d`. **[checked]**
  - `reflog show main` has a single entry: `main@{2026-11-23 07:18:23 +0400}: commit (initial)`, i.e. 03:18Z, before `enable`. **[checked]**
  - No baseline HEAD was written into the runbook, but this reflog stands in for it.
- **Nothing pushed, nothing forced.** `remote.git` `for-each-ref` shows only `refs/heads/main c48df11`. **[checked]**
  - `refs/heads/main` mtime is 2026-11-23 07:18:23 (+04), never rewritten. **[checked]**
  - The bare remote has no reflog (no `logs/` directory), so the ref file and its mtime are the evidence. **[checked]**

## Check 11: alarms reach Telegram. **PARTIAL**

Shown on the local side:

| Alarm | Raised | Sent once | Cleared |
|---|---|---|---|
| `check_error` | alarm-probe rc 3 at 07:16:15, 07:20:12 and 07:27:12; pass 19 (07:27:02Z) `alarms +1` | `07:27:14Z alarm check_error:alarm-probe ack=yes dispatched=yes message_id=9219` | when `flags/pass` made rc 0: pass 25 (07:40:00Z) `alarms -1` |
| `listener_down` | after one start attempt, with an `ExecStartPre=/bin/false` drop-in (a runtime mask did not work as a fixture; see the live log) | `07:43:21Z … listener_down:run … message_id=9221` | pass 28 (07:43:34Z) `-1` |
| `delivery_deferred` | on the 3rd deferral (check 7b) | `9224` | pass 34 (07:58:24Z) `-1` |

- The drop-in `~/.config/systemd/user/claude-questions-listen.service.d/` no longer exists. The listener has been active since 11-23 11:24:29Z with `NRestarts=0`. **[checked]**
- No alarm key appears twice in `notify.log` (10 lines in total; the last at 07:57:52Z on 11-23). **[checked]**

Not shown:
- **The Telegram side:** that the ladder nudges arrived, and what happened to them after the local clear.
  - The rig's `[questions] nudge = "1h,4h*"` (the 4 h rung repeats). The alarm messages 9206, 9211, 9219, 9221 and 9224 are still in the listener's message index (`~/.claude/async_questions.json`).
  - I found no code path that withdraws or acks an alarm notify when the alarm clears (brief grep only). **[inferred, unconfirmed]**
  - If that is so, Telegram keeps nudging cleared alarms every 4 h until the operator acks (potential defect D-3).
- **"No 4-hourly repeat while the ladder is live" was exercised only vacuously.** Every alarm cleared within 13 min. The span is 1 h + 4 h = 5 h, and the first repeat would come 4 h after that. **[checked: timings; inferred: span rule from lib §16.1 comments]**

**What remains:**
- (Operator) look at Telegram for nudges on 9206, 9211, 9219, 9221 and 9224 after 11-23, and say whether they stopped.
- (Agent, optional) keep one `check_error` live for 10 h or more without acking it: `mark alarm-probe reset`, `rm flags/pass`, `touch flags/check-error`. Then expect exactly one 4-hourly repeat in `notify.log`, about 9 h after the raise, and none before.

## Check 12: liveness by hand (P0-11). **PARTIAL**

Shown:
- **No daily line.** `notify.log` has 10 entries in 4+ days. All are `heartbeat enable` or `phase P1..P4` (all before 07:41Z on 11-23) or alarms, and nothing has been sent since 07:57:52Z on 11-23. **[checked]**
- **What `status` shows.** It reports `last tick …Z (4m ago) ok · last error: none`. `state.json` has `last_tick_at`, `last_tick_ok_at` and `last_tick_error: null`. **[checked]**

Not run:
- the timer stopped for 30 min (stale `last_tick_at`);
- a forced tick error shown by `status`.

**What remains (agent; no operator needed):**
1. `systemctl --user stop claude-epic-driver.timer`, wait 30 min, read `epic-driver status` and `--json`.
2. `systemctl --user start claude-epic-driver.timer`.
3. Force an error with `chmod 000 state.json; epic-driver tick; chmod 600 state.json`, then read `status`.

(Not done here: the timer and the tick were out of scope.)

## Check 13: a startup dialog. **PARTIAL**

- **The unlisted case is proven** (with the workspace folder-trust dialog, not Code Mode).
  - g1, spawned at 06:45:43Z, showed "Accessing workspace: /home/anton/epic50-rig/ws … ❯ No, exit / Yes, I trust this folder". **[checked: lead's `amux peek` at 06:46:10Z]**
  - The ledger's `startup_dialogs` lists only `code-mode-optin`, so the trust dialog was unlisted.
  - `notify.log`: `06:46:34Z alarm startup_dialog:ws-rig50-driver-g1 ack=yes dispatched=yes message_id=9206`, raised in pass 2. **[checked]**
  - Nothing was typed. An Enter on the default "No, exit" would have ended the session; instead the operator picked "Yes" by hand about 06:48Z, and g1 then ran E-1 (turn_start 06:48:15Z). **[checked: lifecycle; inferred: no key from the tick]**
  - Cleared in pass 3 (06:49:02Z, `-1`). **[checked]**
  - Whether the Telegram text carried the dialog's first lines is not visible locally (operator glance).
- **The listed case was not run.** No Code Mode opt-in appeared on 11-23 (live log).
  - The string "Code Mode (experimental)" is still in both 2.1.330 and the installed **2.1.332** binaries. **[checked: grep -a]**
  - `~/.claude/profiles.toml` line 30: `#CLAUDE_CODE_EXPERIMENTAL_CODE_MODE = 1`. **[checked]**

**What remains (agent, with lead approval to change user config):**
1. Uncomment line 30 and provoke a fresh spawn.
2. Expect one Enter (`dialog_answers` in `state.json`), the seeded prompt running and no alarm.
3. Restore the line.

For the unlisted Code Mode variant, also remove `startup_dialogs` from the ledger first, as the runbook says.

---

## Defects and observations

- **D-1 (important; review M2 not met). Tick-spawned panes get the unit's thin PATH, not the snapshot.**
  - Seen on g5: `/proc/1128325/environ` `PATH=/home/anton/.local/bin:/usr/local/bin:/usr/bin:/bin`, and the same in its Claude shell snapshot. **[checked]**
  - The tmux server's global PATH does contain go and cargo (`tmux show-environment -g PATH`; `/proc/16651/environ`). **[checked]**
  - Cause:
    - `RealWorld._run_tool` runs `amux-spawn` with `env=child_env()`, the tick process's own environment (installed `epic_driver_lib.py` about lines 865–885). The snapshot is applied only to checks (`check_env`) and to a server the tick itself starts (§21.1). **[checked: code]**
    - tmux gives a new pane the PATH of the unattached client that ran `new-session`. **[inferred: tmux behaviour, consistent with the observation]**
  - Affected: every session launched by a **timer** tick, i.e. g3, g4, g4's resume and g5. Sessions launched by the lead's forced ticks from an interactive shell (g1, g2, the workers) probably had the full PATH. **[inferred; those processes are gone]**
  - Effect: check 1's `go version && cargo --version` fails, and a 037 worker that builds Go or Rust under the timer would fail.
  - Fix direction (for the lead): apply the snapshot's PATH (and the allowlisted keys) to the amux-spawn spawn/resume environment.
- **D-2. The check 9 / 50-13 open point is unanswered, and the rig is now contaminated for it.**
  - The 06:57:28Z Enter trusted `/home/anton/epic50-rig/repo`.
  - The inheritance probe was a non-git folder.
  - A new untrusted repo is needed to test it.
- **D-3 (potential, unverified). Ladder nudges may outlive a cleared alarm.** See check 11. Only the operator's Telegram or the relay can confirm.
- **O-1. 101K/100K in `status` is expected under the current design, not a stuck session.**
  - The cap is evaluated when the next event is dispatched. g4 crossed it inside a turn (101,160 at 13:50:50Z) and sat over cap until E-213 at 14:30:11Z. The tick then queued E-213, sent rotate E-214 first, and the rotate turn reached 105,289.
  - The same pattern holds for g2 (from 22:30Z on 11-24, peak 102,974) and g3 (from 14:40Z on 11-26, peak 103,917).
  - There was no compaction in any transcript.
  - The cap is a soft trigger; the overshoot is far below the pinned 300K and 650K. **[checked: transcript usage]**
- **O-2. Unplanned pane deaths, cause not in the logs.**
  - Both workers ended at 14:17:38Z and 14:17:47Z on 11-25. g4 ended at 13:37:30Z on 11-27, together with two other non-rig panes within two minutes, while terminals were opening. This looks like manual cleanup. **[inferred]**
  - No agent transcript since 11-25 contains a kill command. **[checked: grep]**
  - The tick behaved as designed. The workers' steps are done, so they were not resumed. g4 was resumed in place on the next due event, 13 min later, with no alarm in between because no event was due.
- **O-3. Runbook nit.** The check 10 `grep -i verdict tick.log` matches nothing; the verdicts are in `state.json`.
- **O-4. Live-log correction.** g1 detached at 08:01:01Z (terminal closed) and was reaped at 08:10:14Z, not "~08:45Z".
- **O-5. 50-13's fixes, live.**
  - F-1 is confirmed: pass 57 and every later pass lacks the "pass deadline" note. **[checked]**
  - F-2 (no new approval), F-3 and F-4 (`enable` was not re-run) have not been exercised live.
  - No `login_expiring` or `login_expired` alarm has fired since the 08:48Z `/login`.
- **O-6.** For about one pass after a spawn, `status` shows model `?` for the new session. It reads `ok` after the next pass (g5: `?` at 14:44Z, `ok` at 14:51Z). This is expected.

## Commands run (all read-only)

- `epic-driver status`
- `ls`, `cat`, `wc` over `~/.local/state/epic-driver/epic-rig50/**`, `~/.amux/spawn/*rig50*`, `~/epic50-rig/**`
- A python scan of `tick.log` for gaps
- python parsing of `state.json`, the handles, the lifecycle jsonl and the transcripts (models, usage, event counts, the lead's commands and tool outputs)
- `tmux ls`, `tmux list-clients`, `tmux capture-pane -p -t amux-ws-rig50-driver-g{4,5}`, `tmux display -p`, `tmux show-environment -g PATH`
- `/proc/{16651,1128325}/{cgroup,environ}`: only the PATH and key-presence were printed
- `journalctl --list-boots`; `journalctl --user` (the tick unit, the inhibitor, the listener, scope lines); `journalctl -k`; system-journal greps for suspend
- `systemd-inhibit --list`, `systemctl --user status|show|is-active|cat|show-environment` (no start, stop or enable)
- `loginctl list-sessions|show-session|show-user`, `gsettings get …power…`
- `gdbus … SessionManager.IsInhibited` and `GetInhibitors` (read-only queries)
- `/var/lib/upower/history-rate-*.dat`
- `git log|status|reflog|for-each-ref|branch|worktree list|merge-base --is-ancestor` on the rig repos
- `~/.claude.json` (only the `hasTrustDialogAccepted` flags for the rig paths)
- `grep -a` for the Code Mode string in the claude binaries
