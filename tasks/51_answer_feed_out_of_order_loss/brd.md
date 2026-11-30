# Epic 51 — An answer that arrives after a newer one is never fed back — BRD

Times are UTC unless marked CET. h02 runs on Europe/Berlin, CET, +01:00.
Facts below were re-checked against the code and the live relay database on 2026-11-25.

## 1. Incident

Reported from hyppie-flow. That workspace uses `[questions] sync = "push"`; its PM loop and listener run on
h02 as `anton`.

- **Q-613** was asked on 2026-11-23 at 14:31:58Z and went out as relay message **#9279** (installation 1,
  `anton-h02`).
- Its `escalate_after = "24h"` is **24 h of active time** (`app.py` computes `escalate_at` with
  `advance_active` over the recipient's availability windows), so the escalated copy, #9395, went out at
  2026-11-25 12:32:11Z, about 46 h of wall-clock time later.
- The original was answered by button at **2026-11-25 12:35:00Z**. #9395 was then cancelled (its parent was
  answered).
- `questions-listen` on h02 never applied it. The queue entry stayed `[open]` until it was applied by hand at
  15:46Z (§7).
- The hyppie-flow PM loop recorded "Q-613 still open" on every idle tick. Up to 12:35Z that was true. **The
  loss cost about 2 h 40 min** (13:35–16:15 CET), not the two days of ticks 159–725. From the queue file the
  loop cannot tell a lost answer from a missing one.

## 2. Cause

1. **The feed is ordered by question id, not by answer time.** `GET /v1/answers?after=N`
   (`relay-server/relay_server/app.py:1178-1209`) selects `state = 'answered' AND id > after AND
   installation_id = ?` `ORDER BY id`. Answers arrive in any order.
2. **The listener's watermark is the highest id it has processed** (`.claude/hooks/questions_listen_lib.py`:
   `poll_feed` `:1099`, `process_answer` `:1146`, `_terminal` `:1394`, `_advance_only` `:1381`, all through the
   monotonic `set_feed_watermark` `:581`). Its docstring assumes answer order follows id order.
3. **Timeline for installation 1:** 38 rows with ids above 9279 were answered before 12:35Z. The last of them,
   **#9391, was answered at 10:36:25Z**, and the watermark became 9391. #9279 was answered two hours later,
   below the watermark, so no poll could return it.
4. **Tests did not catch it.** `relay-server/tests/test_answer_feed.py::test_feed_ordering_ascending` answers in
   reverse order but polls once, after all of them. No relay or listener test advances the cursor between an
   answer to a newer id and a later answer to an older one.

**This is not rare.** Any question answered after a newer question of the same installation has been answered
is lost. Slow answers are exactly the ones that tend to be answered last.

## 3. Who is affected

- **Every question and notification sent through the questions MCP** (`ask`, `notify`). Neither tool waits:
  it writes an index entry in `~/.claude/async_questions.json` and returns. The feed is the only path by which
  its answer comes back (`questions-mcp/questions_mcp_lib.py`).
- **Not affected:** callers that wait on one message id through `GET /v1/messages/{id}/answer`, i.e. the
  permission router and `reply_injector.py --message-id N` (via `wait_for_relay_answer`).
- **Lost answers, installation 1, 2026-11-18..25 (17 rows):** questions 8908, 8909, 8912, 8913, 9187, 9219,
  9221, 9224, 9237, 9211, 9294, 9314, **9279**, 9404; permissions 9038, 9087; notification 8961. Only #9279 was
  a queue question (now recovered). #8961 is `kind=notification`, an idle-session message, not an index entry
  (MCP ack-notifications are sent as `kind=question`, epic 23 invariant 10), so nothing was owed. Installation 4
  has no out-of-order rows since August.
- **The h02 index** has 26 entries (ids 8821–9279). Apart from Q-613, every one has a terminal queue status or a
  relay row that is genuinely still open (Q-606 #9264, Q-611 #9273). The workstation index (7 entries) has none
  outstanding.
- **Feeds:** installation 1 is polled by both h02 (`anton`) and the operator's workstation. The h02 listener
  has a second feed, fingerprint `880444c958fb2816`, for the `ux`/`hpl` roles bound to installation 4.

## 4. Requirements

- **R1 — No answer is ever skipped by the feed.** The feed cursor follows the order in which rows *became*
  answered, on every path that marks a row answered.
- **R2 — Rollout in any order.** A new listener against an old relay, and an old listener against a new relay,
  both keep working as they do today. h02 and the workstation are upgraded separately.
- **R3 — A safety net independent of the cursor.** A periodic reconcile finds an index entry whose relay row is
  terminal but whose outcome the listener never recorded, and applies or records it.
- **R4 — One-shot recovery from the CLI.** `claude-questions --apply-relay <id>` replaces the hand recovery of §7.
- **R5 — The recorded answer is the full option text**, not the 64-character button label.
- **R6 — No escalation to the chat the question is already in.**
- **R7 (optional, decision pending) — a hook after an applied answer**, so the workspace's loop can wake.

## 5. Decisions

- **D1 — An answer sequence on the relay.** `messages.answer_seq`, allocated once, when the row becomes
  `answered`, by a database trigger, so every current and future path is covered, in the same transaction as
  the state change. It is relay-wide, unique and never reused. Existing answered rows are backfilled in
  `(answered_at, id)` order (architecture §1).
- **D2 — The feed pages on it when asked.** `GET /v1/answers?after_seq=N` returns rows with `answer_seq > N` in
  `answer_seq` order. Without `after_seq` the feed behaves exactly as today. Every row carries `answer_seq`.
- **D3 — The listener sends both cursors** (`after=<id watermark>&after_seq=<seq watermark>`) and tells the
  relay's generation by whether rows carry `answer_seq`. An old relay ignores `after_seq` and serves `after` as
  today. That is what makes R2 safe: an old relay that ignored a lone `after_seq` would replay the first 500
  answers on every poll.
- **D4 — Index entries record their outcome and their feed.** `IndexEntry` gains optional `outcome`,
  `closed_at` and `token_fp`. The outcome is written in the same locked write as the watermark advance. An
  entry with an outcome is never applied or finalized again.
- **D5 — The store reports "already on record".** `apply_answer` returns a distinct result when an answer block
  citing the message id already exists, so a replay neither re-finalizes (which would strip a late-answer note)
  nor counts it as a fresh apply.
- **D6 — Migration replays from `after_seq=0`.** That is about 1,331 relay rows today, three pages. Rows with no
  index entry are skipped, and entries already on record are recorded without a Telegram edit (D5).
  Ack-notifications written before D4 have no way to know they were finalized, so each is finalized once
  more, with identical text. Accepted.
- **D7 — Reconcile runs hourly per index entry with a `qid` and no outcome, not in `pending`**, through
  `GET /v1/messages/{id}/answer?wait=0` on the entry's feed (D4's `token_fp`; for older entries, each feed in
  turn, since the endpoint is installation-scoped and 404s for the others).
- **D8 — The answer text for a button tap is resolved from the queue entry's rendered `**Options:**` list** by
  `option_idx`, in the store (epic 23 invariant 5), and only when it matches the label the human saw. Otherwise
  the label is kept.
- **D9 — Self-escalation is dropped on the relay.** At send time, an escalation whose target installation is
  bound to the originating chat is stored as no escalation (no error, so clients do not change). The reaper
  clears `escalate_at` without sending for such rows already stored.
- **D10 — `on_applied` is not built until the operator decides** (state.md Phase 0, P0-5). As specified it
  contradicts epic 23 invariant 8 ("No component spawns anything"), and `roles.toml` reaches the listener
  through git sync, so a command in it is code from the remote.

## 6. Out of scope

- The hyppie-flow loop-side half of the wake (its review report, F2).
- Multi-select answers in the feed (`_format_answer_rows` takes `label` or `text`), unless a test written for
  this epic shows they are already wrong. In that case, record it in state.md's log, do not fix it here.
- Re-delivering the 16 other out-of-order rows: none of them is owed anything (§3).

## 7. Access, reproduction and the recovery done

- **h02, the account that runs the loop and listener:** `ssh anton@h02.activecdn.net`.
  - Index: `~/.claude/async_questions.json`.
  - Status: `~/.local/bin/claude-questions --status` in `~/hyppie-flow/hyppie-flow`.
  - Journal: `journalctl --user -u claude-questions-listen`, which logs each poll as
    `GET …/v1/answers?after=N`.
- **Relay database, read-only:** `ssh h02.activecdn.net` (account `user`), then:

  ```
  docker exec -i relay-server-relay-1 python3 - <<'EOF'
  import sqlite3
  c = sqlite3.connect("file:/var/lib/relay/relay.db?mode=ro", uri=True)
  print(c.execute("select id,installation_id,state,created_at,answered_at,parent_message_id"
                  " from messages where id in (9279,9391,9395)").fetchall())
  EOF
  ```

  The container runs Python 3.12 with SQLite 3.46.1. The schema is at version 5.
- **Out-of-order scan:** walk `messages` for one installation ordered by `answered_at`, keeping the running
  maximum id. Every row below that maximum was answered out of order.
- **Recovery, 2026-11-25 16:46 CET on h02 as `anton`:** `lib.Listener(lib.load_listen_config())`, feed
  `3423bf1ef68de96c` (installation 1), `get_answers(after=9278, wait=0)`. Only row 9279 was passed to
  `process_answer`.
  - The result was `applied`, and the Telegram message was finalized.
  - Q-613 reads `[resolved]` with an `<!-- answer:9279 -->` block.
  - Push sync published `06c4c5c8`; its local twin is `29d01bb5` (`questions_git.py:36-40`).
  - The watermarks were unchanged (the primary feed stays at 9413).

## 8. What the handover review changed from spec rev 2

- Scope: every questions-MCP question depends on the feed, not only "questions whose asker has exited".
  `questions_ops.py:164` is `_closed_on_relay`, a status probe, not an asker.
- Two paths mark a row answered (`_record_answer` `app.py:1415` with four call sites, and the group flip in
  `_finalize_group_if_complete` `app.py:1823`), hence the trigger (D1).
- The schema step is v5→v6, not after v3→v4.
- R2/D3 (rollout in either order), D4 (the "terminal record" reconcile needs did not exist), D5 (replay would
  overwrite late-answer finalize text), D9 (`escalate_at` must be cleared), D10 (invariant 8).
- The 567-tick figure overstated the loss. The 46 h escalation gap is explained by active time.

## 9. References

- [spec_rev2.md](./spec_rev2.md): the spec this epic was cut from.
- hyppie-flow `docs/analysis/2026-11-25-pm-tick-loop-review.md` (F0, F2).
- `tasks/23_async_questions/`: the feed, the index and the listener; its state.md invariants bind here.
- `tasks/46_questions_withdraw_and_claims/`: push sync, twins, late answers (D5 there).
