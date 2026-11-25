# Task 51 — An answer that arrives after a newer one is never fed back

**Status:** open · **Type:** fix · **Created:** 2026-11-25 · **Rev:** 2 (review pass, same day)

Rev 2 makes these corrections:

- the test-gap description;
- the reconcile endpoint: it is `GET /v1/messages/{id}/answer`, not `GET /v1/messages/{id}`;
- the complete list of answers that arrived out of order;
- what #9395 was;
- an "Access and reproduction" section, so the task stands alone.

Times are UTC unless marked CET. h02 runs on Europe/Berlin, CET, +01:00.

## Problem

Reported from hyppie-flow. That workspace uses `[questions] sync = "push"`, and its PM loop and listener
run on h02 as `anton`.

- **Q-613** was asked on 2026-11-23 at 14:31:58Z and went out as relay message **#9279**.
- It was delivered to Telegram. The relay's 24 h escalation sent a copy, #9395, at 2026-11-25 12:32:11Z.
- The original was answered by button at **2026-11-25 12:35:00Z**.
- `questions-listen` on h02 never applied it. The queue entry stayed `[open]` until it was applied by hand
  at 15:46Z (see "Recovery done").
- The hyppie-flow PM loop ran **567 idle ticks** (ticks 159–725, 2026-11-23 16:40 to 2026-11-25 16:15 CET),
  each recording "Q-613 still open". From the queue file alone it cannot tell a lost answer from a missing
  one.

## Cause

1. **The feed is ordered by question id, not by answer time.** `GET /v1/answers?after=N`
   (`relay-server/relay_server/app.py:1178-1209`) selects `state = 'answered' AND id > after AND
   installation_id = ?`, `ORDER BY id`. Answers arrive in any order.
2. **The listener's watermark is the highest id it has processed.** In `.claude/hooks/questions_listen_lib.py`:
   - `poll_feed` (`:1099`) reads it;
   - `process_answer` (`:1146`) ends in `_terminal` (`:1394`) or `_advance_only` (`:1381`);
   - both call `set_feed_watermark` (`:581`), which is monotonic.

   Its docstring says "a feed page is id-ordered, but … an out-of-order row must never move the watermark
   backwards". That guards replays, but it assumes that answer order follows id order, and the relay does
   not guarantee that.
3. **The timeline, for installation 1 (`anton-h02`):**
   - 38 rows with ids above 9279 were answered before 12:35Z;
   - the last of them, **#9391, was answered at 10:36:25Z**, and the primary feed's watermark became 9391;
   - #9279 was answered two hours later, below the watermark, so no poll could ever return it;
   - the h02 listener journal for 13:30–13:40 CET shows only `after=9391` (the primary feed) and
     `after=9274` (the second feed).
4. **Tests did not catch it.**
   - `relay-server/tests/test_answer_feed.py::test_feed_ordering_ascending` answers three messages in
     *reverse* order, but polls once with `after=0` after all of them are answered.
   - No relay or listener test advances the cursor between an answer to a newer id and a later answer to an
     older one. `tests/test_unit_questions_listen.py` has no out-of-order case.

## Scope

**Who depends on the feed**

- Live askers collect their answer by id, so they are unaffected:
  - `reply_injector.py --message-id N` and `questions_ops.py:164` use `RelayClient.wait_for_answer`, which
    calls `GET /v1/messages/{id}/answer`;
  - the permission router does the same.
- Only queue-file questions whose asker has exited depend on the feed. These are questions recorded in
  `~/.claude/async_questions.json` with a `qid`.

**What was lost (checked 2026-11-25)**

- Installation 1 answers that arrived below the then-current maximum answered id, 2026-11-18..25 (17):
  - questions: 8908, 8909, 8912, 8913, 9187, 9219, 9221, 9224, 9237, 9211, 9294, 9314, **9279**, 9404;
  - permissions: 9038, 9087;
  - notification: 8961.
- Only **#9279** was a queue question. The h02 index has 26 entries (ids 8821–9279), and every entry
  except Q-613 has a terminal queue status or a relay row that is genuinely still open:
  - Q-606 (#9264) and Q-611 (#9273) are `open` on the relay.
- The workstation index (7 entries) has none outstanding.

**Who shares the feed**

- Installation 1 is used by both h02 (`anton` account) and Anton's workstation, so both listeners poll this
  feed.
- The h02 listener has a second feed, fingerprint `880444c958fb2816`, for the `ux`/`hpl` roles bound to
  installation 4 (`natasha`). Its watermark is 9274.

## Fix

**Relay**

1. **An answer cursor.**
   - Add `answer_seq INTEGER`, allocated from a counter in the same transaction that sets
     `state = 'answered'` (the webhook answer path).
   - Index it by `(telegram_chat_id, installation_id, answer_seq)`.
   - `GET /v1/answers?after_seq=N` pages on it, and each row carries `answer_seq`.
   - Keep `after=` (by id) working for old clients during the rollout.
   - Backfill existing answered rows in `(answered_at, id)` order. This is a schema step, after the v3→v4
     migration tests in `test_answer_feed.py`.
2. **Redeploy.** h02 runs the relay as `relay-server-relay-1`, deployed from
   `/home/anton/.bin/claude-hooks/relay-server` with `docker compose up -d --build` (see
   `relay-server/README.md` "Deploy the relay"). The volume `relay-server_relay-data` is mounted at
   `/var/lib/relay`.

**Listener** (`.claude/hooks/questions_listen_lib.py`)

1. **The watermark becomes the answer cursor** (`after_seq`), stored per feed fingerprint next to today's
   `watermarks` map.
2. **Migration.** With no seq watermark recorded, replay from `after_seq=0`.
   - Rows with no index entry are skipped (`process_answer` step 1).
   - The index is small: 26 entries on h02 today.
   - **Verify before relying on replay:** that an already-applied entry is a no-op in the queue file
     (invariant 3), and decide whether re-finalizing its Telegram message (`_finalize`, `:1306`; the
     late-answer path at `:1290`) is acceptable or must be skipped.
3. **A reconcile pass that doesn't depend on the cursor**, for example hourly:
   - for each index entry with a `qid` and no terminal record, call `GET /v1/messages/{id}/answer` with
     `wait=0`;
   - an answer goes through `process_answer`;
   - `cancelled` and `expired` are recorded;
   - this catches any future feed defect.

**CLI.** `claude-questions --apply-relay <id>` runs `process_answer` for one relay row, fetched by id. It
replaces the hand recovery below.

## Secondary findings, same incident

1. **The recorded answer is cut off.** `questions-mcp/questions_mcp_lib.py:283` truncates option labels to
   64 characters for Telegram's button cap. The relay's feed row carries that label as `answer_text`
   (`app.py:1301-1302`), and the listener writes it into the queue file. Q-613 now reads
   "1. (a) Fresh-load determinism is the criterion; amend 101-001's pro".
   - **Fix:** when `option_idx` is present, write the full option text from the queue entry or the ask
     payload, and keep the label as `via`.
2. **Escalation to the same person.**
   - The ask carried `escalate_after` from `[questions] escalate_after = "24h"`, plus an `escalate_to`
     token. That token is installation 1 itself, because `@htl` falls back to the operator on h02.
   - So #9395 (reaper pass 4, `reaper.py:1050-1070`) was a second copy in the same chat.
   - **Fix:** skip escalation when the target installation and chat equal the original's.
3. **No wake after an applied answer.** The answer lands in the queue file and nothing tells the
   workspace's loop. hyppie-flow's watchdog wakes only on child state or a 3 h hygiene cadence, so after
   the hand recovery iter-101 still waits for the next hygiene tick.
   - **Fix:** an optional `[questions] on_applied = "<command>"` in `roles.toml`, run after a successful
     apply with the qid, the relative path and the relay id. The loop-side half lives in hyppie-flow (its
     review report, F2).

## Tests

- **Relay:**
  - ask A, then B; answer B; poll; answer A; poll with the cursor from the first page. A is returned.
  - The same with both answers in one page.
  - The backfill orders by `answered_at`.
- **Listener:**
  - with a fake relay that answers out of order, both queue entries are applied;
  - the watermark migration replays without double-applying;
  - the reconcile pass applies a skipped answer, records `cancelled`, and treats an already-applied entry
    as a no-op.
- **Fakes:** the relay fake must allow answering in any order with polls in between. Today's tests never
  do this.

## Access and reproduction

- **h02, the account that runs the loop and listener:** `ssh anton@h02.activecdn.net`.
  - Listener index: `~/.claude/async_questions.json`.
  - Status: `~/.local/bin/claude-questions --status`, run in `~/hyppie-flow/hyppie-flow`.
  - Journal: `journalctl --user -u claude-questions-listen`. It logs every poll as
    `GET …/v1/answers?after=N`.
  - The installed `~/.claude/hooks/questions_listen_lib.py` and `questions_git.py` matched this repo's
    copies on 2026-11-25 (`md5 3736046c…`, `5f4b6b07…`).
- **Relay database, read-only:** `ssh h02.activecdn.net` (account `user`), then:

  ```
  docker exec -i relay-server-relay-1 python3 - <<'EOF'
  import sqlite3
  c = sqlite3.connect("file:/var/lib/relay/relay.db?mode=ro", uri=True)
  print(c.execute("select id,installation_id,state,created_at,answered_at,parent_message_id"
                  " from messages where id in (9279,9391,9395)").fetchall())
  EOF
  ```

- **Out-of-order scan:** go through `messages` for one installation ordered by `answered_at`, keeping the
  running maximum id. Every row with an id below that maximum was answered out of order. Then check
  whether it has an index entry with a `qid` whose queue heading is still `[open]`.

## Recovery done 2026-11-25 (for the record)

- **Where and when:** on h02, as `anton`, at 16:46 CET.
- **How:** `lib.Listener(lib.load_listen_config())`, the feed with fingerprint `3423bf1ef68de96c`
  (installation 1), and `get_answers(after=9278, wait=0)`. Only row 9279 was passed to `process_answer`.
- **Result:** `applied`.
  - The Telegram message was finalized (`PATCH /v1/messages/9279` 200).
  - The hyppie-flow `docs/questions/for-tech-lead.md` Q-613 heading reads `[resolved]`, with an
    `<!-- answer:9279 -->` block.
  - Push sync published `06c4c5c8` on `origin/main`. Its local twin in the ahead-of-upstream checkout is
    `29d01bb5`; see `questions_git.py:36-40`.
- **Watermarks:** unchanged (monotonic; the primary feed stays at 9413).

## References

- hyppie-flow `docs/analysis/2026-11-25-pm-tick-loop-review.md` (F0, F2): the loop-side report.
- `tasks/23_async_questions/` (the index and the listener).
- `tasks/46_questions_withdraw_and_claims/` (push sync, twin commits).
