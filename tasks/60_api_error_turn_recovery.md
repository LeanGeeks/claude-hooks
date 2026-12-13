# Task 60 — Recover a driver session whose turn died on an API error

**Status:** design, not implemented · **Type:** fix (epic driver + amux-spawn producer + installer) · **Created:** 2026-12-13 · **Rev:** 1

Found on 2026-12-13 in the acdn-workspace (epic-037 run). Code references are to `6e94e40`, which is what is
installed (`stamps ok (6e94e40)`).

## Incident (epic-037, 12-11 07:00Z → 12-13 07:29Z, 48.5 h)

- 12-11 07:00:36Z: the tick sends the keep-warm `PING` to the manager `acdn-workspace-037-driver-g30`.
  `turn_start` is logged (lifecycle seq 29).
- Claude Code retries for 3 min (12 `api-request` lines). At 07:03:59Z it writes a synthetic assistant entry:
  `isApiErrorMessage: true`, `error: "server_error"`,
  `API Error: Can't reach the API server — check your internet or DNS (EAI_AGAIN)`.
  The pane goes back to an empty prompt with the dim placeholder `Resend your message to try again`.
- **No `stop` lifecycle event follows.** Claude Code does not fire `Stop` for a turn that ends on an API error.
  It fires `StopFailure`, which `spawn_producer_hook.KNOWN_EVENTS` doesn't handle and `install.sh` doesn't
  register. So `claude_event_reducer` keeps `turn_open = True` indefinitely.
- What the open turn blocked:
  - `session_ready()` / `choose_action()` answer `ACT_WAIT "alive, not idle (busy)"` on every pass.
  - E-370 → E-371 → E-372 → E-373 were each superseded while still queued, with 0 deferrals (waiting is
    not counted as a deferral).
  - Steps `h02-img037-export`, `monterey-export-mark` and `h01-export` sat `inflight` behind the queue.
  - The `x0-offboard` approval answer was not settled.
  - The operator's Q-035 answer (12-13 06:16Z) was not delivered.
- `session_stuck` did fire, but it flapped about 48 times: raised at :10, cleared by condition at :40, every
  hour. `reading.activity_at` is the transcript **mtime** (`keep_awake_hook.transcript_activity`). Claude Code
  appends untimestamped metadata lines to idle transcripts (`mode`, `permission-mode`, `session-owner`,
  `ai-title`, …; task 58 measured about every 10 min), and each append resets the "no growth" clock. An hourly
  raise-and-withdraw pair reads as noise, so the stall went unnoticed for two days. The `step_timeout` alarms
  for the three steps were the only steady signal.
- Recovery was manual: typing `continue` into the pane at 12-13 07:29Z. The session resumed, and the turn
  closed normally.

## Problems

1. **P1: a turn that ended on an API error is read as open indefinitely.** The lifecycle log never closes it.
   The §12.4 limit path handles only `error == "rate_limit"` and works through `state.limits`. It does not
   close the turn either.
2. **P2: nothing retries the turn.** Even with the turn closed, a failed *event* turn has no verdict.
   Today that leads to `verdict_missing` and one reminder. It should instead re-run once the network is
   back.
3. **P3: the input box reads as not empty after an error.** `parse_input_box` returns `BOX_TEXT` for the
   placeholder `Resend your message to try again` (capture-pane drops the dim attribute). Even with P1 fixed,
   every delivery would be deferred with `input box not empty`, and `delivery_deferred` fires after 3 deferrals.
4. **P4: `session_stuck` flaps on metadata appends.** Activity has to mean conversation progress, not file
   mtime.

## Design

### A. Close the turn: a `stop_failure` lifecycle event (P1)

- `spawn_producer_hook.py`:
  - Add `"StopFailure"` to `KNOWN_EVENTS`.
  - Add a handler that appends
    `{"event": "stop_failure", "state": "failed", "error": <payload error type>, "background_tasks_count": …,
    "permission_pending": false}`.
  - The error type comes from the hook payload. Claude Code matches `StopFailure` on the error type
    (`rate_limit`, `authentication_failed`, `billing_error`, `invalid_request`, `server_error`,
    `max_output_tokens`, `unknown`). **60-01 captures a real payload** before this is coded against field
    names.
- `lifecycle_events.py`: add `EVENT_STOP_FAILURE = "stop_failure"`.
- `claude_event_reducer.py`:
  - `stop_failure` sets `turn_open = False`, `has_stop_event = True`, `last_stop_state = "failed"` and
    `last_failure = {ts, error}`.
  - The state hint becomes `idle` (the TUI is at an empty prompt).
  - A later `turn_start` clears `last_failure`.
- `install.sh` (amux hooks builder, ~l.719): register `StopFailure` alongside `Stop`, and add it to the
  wiring check at ~l.592.
- **Transcript fallback** (older Claude Code, a hook that didn't run, or sessions spawned before the
  install):
  - `_reconcile_liveness` treats a turn as failed when all of these hold:
    - the reducer says `turn_open`;
    - the last assistant entry is `is_api_error`, with a timestamp after the last `turn_start`;
    - no `tool_shell` is running;
    - no timestamped user or assistant entry follows it.
  - `facts.turn_open` becomes False and `facts.failed_turn = {at, error, source: "transcript"}` is set.
  - This is the path that would have caught g30, and it is what the tests pin.
- `rate_limit` keeps its §12.4 meaning: `state.limits`, `ACT_HOLD`, and no retry before the reset. Part B
  never retries a rate-limited turn.

### B. Retry the failed turn (P2)

- A new reconcile step, `_reconcile_failed_turns`, runs after `_reconcile_limits` and before dispatch. For
  each live session with a `failed_turn` it decides what to do from the error class and from what the
  failed turn was.

| Error class | Action |
|---|---|
| `server_error`, `unknown` (network, DNS, 5xx, overloaded) | Retry with backoff (below). |
| `rate_limit` | §12.4 as today. No retry here. |
| `max_output_tokens` | Retry once with the resume line. Then alarm. |
| `authentication_failed`, `billing_error` | No retry. Alarm `turn_failed` (auth also hints at `login_expired`). |
| `invalid_request` | No retry: resending the same context fails the same way. Alarm `turn_failed` so the operator can choose a rotation. |

- **What to send on a retry:**
  - **A queued outbox event for the session:** deliver it through the normal §9.3 path. The session counts
    as idle, so that delivery *is* the retry. This is the g30 case: E-373 would have gone in at the first
    pass after the network came back.
  - **Otherwise, if the failed turn was a `PING`:** nothing to resume. Clear `failed_turn` and let the
    keep-warm logic decide as usual.
  - **Otherwise (the failed turn was an event or reminder turn):** send a fixed resume line:
    `RESUME: your previous turn ended on an API error (<error>, <ts>). Continue E-<n> from where it stopped and end with its verdict line.`
    Record it as a send on the outbox entry, so §10 confirmation and the verdict rules apply unchanged.
    The reminder budget is not spent.
- **Backoff and network gate:**
  - **Network gate:** a retry is attempted only when a cheap probe passes: a DNS lookup of
    `api.anthropic.com` plus a TCP connect to :443, bounded at 3 s. It runs in the effects phase, under the
    pass's time budget.
  - **Failed probe:** no send and no attempt counted. The pass records `net_down_since`.
  - **Attempt spacing:** at least 1 tick (10 min) after the error, then 10, 20 and 40 min, capped at 60 min.
  - **Retry cap:** 6 attempts per failed turn (`FAILED_TURN_MAX_RETRIES`). A new error entry after a retry
    counts as the next attempt. Attempts reset when a turn completes normally.
- **Alarms:**
  - `turn_failed:<session>` is raised once when the class is not retryable, the retry cap is spent, or the
    network has been down for 2 h or more (`net_down_since`). The detail names the error, its time, the
    attempts, and the queued events waiting on the session.
  - It clears only when a turn completes with a normal `stop` (no condition flapping, see C).
  - It goes to the operator through the existing alarm path.
- **State:** `rec["failed_turn"] = {at, error, source, attempts, next_at, last_probe}` on the session record.
  `epic-driver status` shows it in SESSIONS as `failed (server_error, 2 tries, next 08:20)` instead of `busy`.

### C. Read the post-error placeholder as an empty box (P3)

- `parse_input_box`: when the bottom box content equals a known Claude Code placeholder, return
  `BOX_EMPTY`.
- The placeholders live in a tuple: `INPUT_PLACEHOLDERS = ("Resend your message to try again",)`, with room
  for more.
- Typed input replaces a placeholder, and the 12-13 manual `continue` was typed over this one without
  trouble. So sending is safe.
- A stricter alternative is to capture with `-e` and treat content that is entirely in the dim SGR
  attribute as a placeholder. It is more general but changes every capture path. **Recommend the exact-string
  list**: it fails safe (an unknown placeholder stays a deferral and raises `delivery_deferred`, as today).

### D. Measure stuck by conversation progress, not mtime (P4)

- Add `SessionReading.progress_at`, which is the latest of:
  - the last **timestamped** transcript entry of type `user`, `assistant` or `api-request` (main transcript
    and subagent transcripts);
  - the last lifecycle event.
- `_reconcile_stalls` uses `progress_at`. `activity_at` (mtime) stays for keep-awake and retire, where any
  touch counts.
- **Hysteresis:** once raised, `session_stuck` clears only when `progress_at` moves past `raised_at`, or the
  turn closes (`stop` / `stop_failure`), or the session dies. It no longer clears because a metadata line
  moved the mtime. That removes the hourly raise-and-withdraw.
- With A in place, an API-error stall shows up as `failed_turn` (B) and never as `session_stuck`.
  `session_stuck` stays for real hangs: a turn open, no shell, no progress.

### E. Smaller items found on the way

- **E1. Waiting has no alarm of its own.** E-370 → E-373 waited 48 h with 0 deferrals. Add
  `delivery_waiting:<event>` when an event has waited for a busy session longer than the role's
  `stuck_after` × 2 (60 min by default). The detail says why (`turn open since …`, `permission prompt`, …).
  It carries across supersessions (the `deferrals` field already does).
- **E2.** The pane showed `✔ Update installed · /restart to apply`. That is out of scope: rotation picks up
  new versions, and live restarts are not the driver's job.

## Tests (fixtures from the g30 transcript and lifecycle log, trimmed)

1. The reducer: `turn_start` then `stop_failure` gives `turn_open False`, hint `idle`, and `last_failure` set.
   A following `turn_start` clears it.
2. Transcript fallback: lifecycle `turn_start` with no stop, plus a tail with a synthetic `server_error` entry
   and then only metadata lines, gives `failed_turn` (`source: transcript`) and `turn_open False`.
3. A failed PING turn with E-373 queued and the probe passing delivers E-373 in that pass. No resume line,
   no deferral.
4. A failed event turn with nothing queued sends the resume line once, records it as a send on the outbox
   entry, and confirms it through §10.
5. With the probe failing, no send and no attempt. After 2 h, one `turn_failed`. It stays raised across 10
   passes (no flap) and clears on a normal `stop`.
6. `rate_limit`: unchanged §12.4 behaviour. No retry from B (a regression guard).
7. `authentication_failed` / `invalid_request`: no send, `turn_failed` raised at once.
8. Retry cap: 6 consecutive failed retries, then `turn_failed`. A completed turn resets the count.
9. `parse_input_box` reads the placeholder pane (the 12-13 capture) as `BOX_EMPTY`. Real typed text is still
   `BOX_TEXT`.
10. `session_stuck`: metadata-only appends every 10 min don't clear a raised alarm. Timestamped progress
    does.
11. `delivery_waiting`: raised once after 60 min behind a busy session, and carried over by a supersession.
12. Installer: `StopFailure` is registered and the wiring check sees it. Run with
    `CLAUDE_INSTALL_NO_EXTERNAL=1`.

## Subtasks

- **60-01 Spike (≤1 h):**
  - Capture a real `StopFailure` hook payload on the installed Claude Code (2.1.346). Cut the network for a
    throwaway amux-spawn session, for example with a bogus `HTTPS_PROXY`.
  - Confirm three things: the field names, that `Stop` really doesn't fire, and the exact placeholder text.
- **60-02:** A: the producer, reducer, installer and transcript fallback.
- **60-03:** B: `_reconcile_failed_turns`, the probe, backoff, the `turn_failed` alarm and the status column.
- **60-04:** C (the placeholder) and D (`progress_at` + hysteresis).
- **60-05:** E1 `delivery_waiting`.
- **60-06:** Review, then install between ticks (O-3: never mid-tick) and re-stamp. Live check: one forced
  outage on a scratch run, not on 037.

## Decisions for the operator (recommendations in bold)

- **D1. Retry budget:** **6 attempts with 10→60 min backoff, gated by the network probe**. The alternative
  is retrying on every tick with no cap.
- **D2. A failed event turn with nothing queued:** **send the fixed `RESUME:` line**. The alternative is
  re-sending the original event text, which duplicates a possibly long event and makes §10 confirmation
  ambiguous.
- **D3. `invalid_request`:** **alarm only**. The alternative is an automatic rotation (`ACT_SPAWN_NEXT`
  seeded with the prior transcript), which could hide a real bug in an event.
