# Task 61 — An interrupted question group can leave one card live, and its taps go nowhere

**Status:** done · **Type:** fix · **Created:** 2026-12-18 · **Rev:** 2

Found from live use: a Telegram question still had its buttons and `#unanswered` the morning after the
session that asked it had moved on. The operator tapped an option, the chat accepted it, and nothing
received it.

Follows [epic 26](./26_interrupted_request_cleanup/state.md) and changes one of its decisions (§Fix 1).

## Evidence (all times UTC)

One `AskUserQuestion` call with three questions, from a dr_remi subagent. Relay group `348de9df…`.

| Relay row | Telegram id | Question | Store row | Closed by (store) | Relay state on 2026-12-18 07:00 |
|---|---|---|---|---|---|
| 11039 | 12803 | 1/3 | `37bbbbdc6499` | `interrupted` | **`open`**, with a recorded answer |
| 11040 | 12804 | 2/3 | `1abaa8d6e189` | `orphaned` | `cancelled` |
| 11041 | 12805 | 3/3 | `554b148a4d54` | `orphaned` | `cancelled` |

1. **2026-12-17 21:11:25–28** — the three messages are sent.
2. **21:14:34.409** — the coordinator session stops the subagent. The hook logs
   `Interrupt: signal 15; revoking 3 live row(s)`.
3. **21:14:35.118** — row 1 is marked `resolved_terminal` / `interrupted`. That one write took 0.7 s: the
   store is 24 MB, and every update rewrites all of it.
4. **21:14:35.632** — row 2 gives up on the store lock after its 0.5 s budget. This is the hook's last log
   line. There is no line for row 3, and the relay got no cancel from the hook, so the process was
   probably killed 1.2–1.7 s after the SIGTERM (inferred; nothing logs a SIGKILL).
5. **21:14:43.572** — the orphan sweep closes rows 2 and 3, which are still `pending`, and cancels 11040 and
   11041 (21:14:44.7, 21:14:44.9). Row 1 is already terminal, so the sweep skips it. **11039 is never
   cancelled.**
6. **2026-12-18 06:02:00 and 06:02:03** — the operator's taps on 11039 are recorded as a provisional answer
   (`3. Don't record`). The group needs an answer from every member, and two are cancelled, so it can never
   complete. The answer never reaches the feed (`answer_seq` is null), and no session was waiting for it.

It was the only `open` row with a recorded answer in the relay database.

This is not the defect fixed in `6e38ed9`/`ed0c9f9`. There a cancel reached the relay and its Telegram edit was
lost. Here the cancel was never sent.

### What it cost

The asking agent had already been told to continue without answers, and recorded the opposite decision as
provisional (dr_remi, CRM epic 092, P5). The operator believed they had overruled it.

## Problem

1. **Hook: "state first, buttons second" hides the card from the layer that would close it.** `_on_interrupt`
   marks every row terminal and only then sends the cancels. If it is killed in between, the marked rows have
   live cards, and `sweep_orphaned_requests` looks only at `pending` rows. 26-01 decision 1 accepted this
   ("the relay reaper takes the buttons at TTL"), on the assumption that marking is cheap. At 24 MB it isn't.
2. **Relay: a group with a closed member stays answerable.** Once one member is cancelled or expired the group
   can't finalize, but its open members keep their buttons, tag and reminders, and a tap gets
   `Selected: …`. If every member has a provisional answer, including the cancelled one, the last tap
   even reports `Submitted ✓`.

## Fix

### 1. Hook — a row is marked only once its card is closed

`permission_request_hook.py`, `_on_interrupt`:

- Send the cancels first, one thread per card, within one shared 1.0 s budget (unchanged).
- Then mark the rows whose cancel was confirmed, and the rows that have no card.
- Leave every other row `pending`. Its owner is about to be gone, so the next sweep closes it as `orphaned` and
  cancels its card. A repeated cancel is harmless: the relay's cancel is idempotent.

This reverses 26-01 decision 1 and, for layer 1 only, epic 26 invariant 5. Decisions 2–5 stand: `os._exit(0)`,
exit code 0, nothing raised, and bounded revokes.

### 2. Relay — closing one member closes the group

`relay_server/app.py`:

- **On cancel:** after a member is cancelled, its still-open siblings are cancelled too, with the same steps as a
  normal cancel: flip, untagged re-render without buttons, reminder deleted, waiters woken. An edit lost to a
  passing failure keeps `render_dirty` for the cleanup sweep. This runs on every cancel call, not only the one
  that flipped the row, so a repeated cancel repairs an earlier partial one.
- **On a tap or a text reply** to an open member of such a group: record nothing, close the open members, and say
  so. A tap gets the toast `No longer waiting for an answer`; a reply gets `That one's already been handled.`
  This covers a member that expired first, and a message that was still being sent when the group was cancelled.
- **A member whose send is still in flight** (`telegram_message_id` 0) is skipped by the close, and closed by the
  create path as soon as the send lands. Cancelling it early would strand a live card on a closed row, which no
  pass would ever clean up.
- Scoped to the same installation, chat and `group_id`.

Safe for existing clients: the hook always treats the group as a unit. Any cancelled or expired child already
makes it abandon the whole group, and all its cleanup paths cancel every member.

Either half alone would have prevented this incident. Both are wanted: the hook fix also covers single
questions and permission prompts, and the relay fix covers any client that dies mid-cleanup.

## Not changed

- **The sweep and PostToolUse** also mark first and cancel second. If the relay is unreachable at that moment,
  the card stays until its TTL. Retrying would put network waits on every tool call (epic 26 H1/H5). For a group,
  one successful cancel now closes all of it.
- **The size of the store.** 13,190 rows, 24 MB; each update takes about 0.7 s. It deserves its own task.
- **Answers tapped on a dead group are not delivered late.** The call they belonged to is over.

## Tests

- **Hook** (`tests/test_integration_permission_request.py`, `TestSignalHandler`):
  - confirmed cancels → rows marked `interrupted`;
  - a cancel that fails, raises or exceeds the budget → that row stays `pending`, the others are marked;
  - cancels are sent before any row is marked, and in parallel;
  - the incident: a row left `pending` by the handler is returned by `sweep_orphaned_requests`.
- **Relay** (`relay-server/tests/test_question_groups.py`):
  - cancelling one member closes its siblings: state, no keyboard, no tag, waiters woken, reminder deleted;
  - cancelling the rest afterwards still returns 200;
  - a tap and a reply on an open member of a dead group record nothing and close it (cancelled and expired
    sibling; single- and multi-select);
  - a dead group whose members all have provisional answers is not submitted;
  - a lost sibling edit is retried by the sweep;
  - another group, another installation, and an answered group are untouched.

## Rollout

1. Clear 11039 in production by cancelling it through the relay API. **Done 2026-12-18.**
2. Relay: redeploy on h02 (needs the operator's go-ahead: the relay has several users).
3. Hooks: `./install.sh --yes` on the workstation, then on h02. The two halves are independent, so order
   doesn't matter.

## Done when

- Stopping an agent that waits on several questions leaves no live card, even if the hook is killed mid-cleanup.
- A tap on a question nobody is waiting for is never shown as accepted.
- Both suites are green.

## Log

- **2026-12-18** — filed from the incident above; operator approved both fixes and clearing 11039.
- **2026-12-18 — 11039 cleared** through the relay's cancel endpoint: `cancelled`, `render_dirty` 0, reminder gone.
- **2026-12-18 — both halves implemented; not committed or deployed yet.**
  - Relay suite: 526 → 537 passed (538 after the review fix below). Ten of the first eleven new tests fail on the old `app.py`; the eleventh (a late cancel
    of an answered group) guards behaviour that must not change.
  - Replayed the incident with real processes: local relay with the fake Telegram backend, throwaway HOME, synthetic
    13,000-row / 24 MB store, SIGTERM, SIGKILL 0.6–1.4 s later, then one PostToolUse. Twenty runs over the four
    old/new combinations. Old hook + old relay left a live card that the sweep could not see in one of its five
    runs (the leak depends on what the hook is doing when the signal lands). None of the fifteen runs with at least
    one new half did. With the new hook all three cards were closed before the kill in every run.
  - In several runs the handler could not mark some or all rows before the kill. With the new order that is
    harmless: the sweep closes them as `orphaned`.
  - Root suite: 3,677 run, 0 failed, 2 skipped (was 3,674; three new tests), all 54 modules.
- **2026-12-18 — pre-commit review found one regression in the first version, fixed.** Closing a group also flipped a
  member whose Telegram send was still in flight; the message would then have arrived with live buttons on a
  cancelled row, beyond the reach of both expiry and the sweep. Now handled by the create path, with a test. Also:
  a revoke thread that fails to start can no longer raise out of the signal handler.
- **2026-12-18 — rolled out** (operator's go-ahead in the conversation). Commit `4355eb2`.
  - Relay on h02, 07:39Z: healthy about 17 s after the restart; 10,982 messages, 7 installations and schema 7 unchanged;
    no flagged rows, no 5xx in the log. Rollback image: `relay-server-relay:pre-61`.
  - Live check with a two-question test group (11066, 11067; deleted afterwards): cancelling one closed the other
    in 0.30 s, and the client's later cancel of it still succeeded.
  - `./install.sh --yes` on h02 and on the workstation (between driver ticks): `settings.json` identical before and
    after, installed hook matches the repo, listener on h02 active.
  - The hook half has not been exercised by a real interrupt yet. Evidence to look for after one:
    `Interrupt: signal 15` in `~/.claude/permission_request_debug.log`, and no `open` member left in that group.
