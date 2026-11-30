# Epic 51 — Architecture

Read [brd.md](./brd.md) first. Section numbers here are cited by the task files.

## 1. Relay: the answer sequence (D1)

**Schema v6** (`relay-server/relay_server/db.py`, `SCHEMA_VERSION` 5 → 6; `MIGRATIONS[6]`; and the fresh-schema
DDL, so a fresh v6 database and a migrated one are identical, the way `test_v3_to_v4_and_fresh_schemas_identical`
checks v4):

- `ALTER TABLE messages ADD COLUMN answer_seq INTEGER;`
- `CREATE UNIQUE INDEX messages_answer_seq_unique ON messages(answer_seq) WHERE answer_seq IS NOT NULL;`
  This makes `MAX(answer_seq)` an index lookup and makes a duplicate impossible.
- `CREATE INDEX messages_answer_feed_seq ON messages(telegram_chat_id, installation_id, answer_seq);`
- **The allocation trigger:**

  ```sql
  CREATE TRIGGER messages_answer_seq_alloc
  AFTER UPDATE OF state ON messages
  FOR EACH ROW WHEN NEW.state = 'answered' AND NEW.answer_seq IS NULL
  BEGIN
    UPDATE messages
       SET answer_seq = (SELECT COALESCE(MAX(answer_seq), 0) + 1 FROM messages
                          WHERE answer_seq IS NOT NULL)
     WHERE id = NEW.id;
  END;
  ```

  The subquery repeats the partial index's `WHERE`, so SQLite can use that index for `MAX`. Verify with
  `EXPLAIN QUERY PLAN` in a test or in the report.

  It runs inside the statement that flips the state, so inside that statement's transaction. The group flip
  (`_finalize_group_if_complete`, a multi-row `UPDATE`) fires it once per row, and each row gets its own number.
  No Python call site allocates; none may. Recursive triggers are off by default in SQLite. The inner `UPDATE`
  does not touch `state`, so it does not re-fire.
- **Backfill**, existing `state = 'answered'` rows in `(answered_at, id)` order. A `NULL` `answered_at` sorts
  first, though none exists today (1,331 rows, 0 NULL). Use a temporary table keyed by `id INTEGER PRIMARY KEY`
  filled with `ROW_NUMBER() OVER (ORDER BY answered_at, id)`, then one `UPDATE … WHERE state = 'answered'`, then
  drop it. A correlated subquery over an unindexed derived table is O(n²); do not use one. SQLite in the
  container is 3.46.1 (window functions exist since 3.25).
- **Grouped rows:** `answered_at` is the time of the provisional tap (`_record_provisional`), not of the group
  flip, so the backfill order of a group is approximate. That is harmless, because every listener replays from 0
  (§5). From v6 on, the trigger orders by the flip itself.

**The feed** (`GET /v1/answers`):

- A new optional query parameter `after_seq: int | None`.
  - **Present:** `WHERE telegram_chat_id = ? AND installation_id = ? AND state = 'answered' AND answer_seq > ?
    ORDER BY answer_seq LIMIT 500`. Applies to the fast path and to the parked re-fetch alike.
  - **Absent:** exactly today's query by `id`. When both are given, `after_seq` wins and `after` is ignored.
- Every row (both modes) gains `"answer_seq": <int>`. This is additive; old clients ignore unknown keys.
- The long-poll wake is unchanged: `_record_answer` and the group flip already notify `answer_waiters`.

**The per-id endpoint** (`GET /v1/messages/{id}/answer`, `AnswerResponse` in `models.py`): it gains optional
`answered_at` and `answer_seq` (`None` unless answered). Additive, so the permission router and
`wait_for_answer` are unaffected. §6 and §7 need `answered_at`.

**`RelayClient.get_answers`** (`relay-server/relay_server/client.py`; the hooks import this client) gains an
optional `after_seq: int | None = None`. It is sent only when not `None`, so today's callers send byte-identical
requests.

## 2. Relay: no escalation into the same chat (D9)

- **At send** (`app.py` ~`:655-685`, where `escalate_to_token` is resolved to `esc_inst`): also select
  `telegram_chat_id`. When it equals the originating chat, set `escalate_to_token_hash` and `escalate_at` to
  `NULL` and carry on. No 422, so no client change. Log at info with the message id.
- **In the reaper** (`reaper.py` pass 4, after `target_inst` is resolved, ~`:1149`): when `target_chat_id`
  equals the row's `telegram_chat_id`, clear `escalate_at` (so the row is not re-selected every tick), send
  nothing, log at info, and `continue`. This covers rows stored before the deploy.
- The nudge ladder (`next_nudge_at`) is untouched. It is the reminder for the same chat.

## 3. Listener: the answer cursor (D2, D3)

`Index` (`questions_listen_lib.py`) gains `seq_watermarks: dict[str, int]`, keyed by feed fingerprint like
`watermarks`. It is optional on read; absent means `{}`.

- **Poll** (`poll_feed`): `get_answers(after=<feed_watermark>, after_seq=<seq watermark or 0>, wait=…)`.
- **Mode per page:** if any returned row carries `answer_seq`, the relay is v6 and the page is in `answer_seq`
  order. Otherwise the relay is old and the page is in id order, as today.
- **Advance**, in the same locked write that records the row's terminal outcome (epic 23 invariant 2):
  - the id watermark to `max(current, id)`, as today. It is kept current so a relay rollback degrades to
    today's behaviour, not to a replay storm;
  - and, when the row carries `answer_seq`, the seq watermark to `max(current, answer_seq)`.
  Both are monotonic.
- **`--status`** shows both watermarks per feed. The status file (`Feed.public`) gains the seq watermark.
- **The rollout matrix** each implementer must keep true:

  | listener | relay | result |
  |---|---|---|
  | old | old | today |
  | old | v6 | today (`after=` path, rows have an extra key) |
  | new | old | today (`after_seq` ignored, rows have no `answer_seq`, the id cursor advances) |
  | new | v6 | fixed |

## 4. Listener: index entries record their outcome and their feed (D4, D5)

`IndexEntry` gains three optional fields, omitted from `to_dict` when `None`, like `qid` and `role`:

- `outcome`: `"applied" | "late" | "acked" | "cancelled" | "expired" | "missing"`;
- `closed_at`: UTC ISO-8601;
- `token_fp`: the fingerprint (never the token) of the installation that sent the message.

Who writes what:

- **`token_fp`** is written when the entry is created: by the questions MCP (`questions_mcp_lib.py` §6 of `ask`
  and the `notify` path, through `add_message_entry`; it knows the token it sent with), and by the listener when
  it learns the feed of an entry that has none (the feed that carried its answer; §6's probe).
- **`outcome` / `closed_at`** are written by `_terminal` on success (`applied`, `late`), by `_advance_only` for an
  ack (`acked`), and by reconcile (§6). A failure that goes to `pending` writes no outcome. It is written in
  the same `mutate_index` call as the watermark advance, never in a second write.
- **`process_answer` step 1b:** an entry that already has an outcome is skipped: no apply, no finalize, only the
  watermarks advance. That is what keeps the §5 replay and the §6 reconcile from repeating work.

**The store** (`questions_store.py`): `ApplyResult` gains `ALREADY = "already"`. `apply_answer` returns it where it
now returns `APPLIED` "located by an existing marker" (`:1685`) and in the equivalent branch of `_locate`. In the
listener's `_apply`, `ALREADY` is success with **no finalize**, and the outcome recorded is `applied`. Today
`_apply` maps any unknown result to `not_found`, so this must be handled explicitly. The only production caller
of `apply_answer` is the listener (`:1244`); tests assert `APPLIED` on fresh applies and stay as they are.

## 5. Listener: migration (D6)

There is nothing special to code. A feed with no `seq_watermarks` entry polls with `after_seq=0`, and against a
v6 relay that replays the installation's whole answer history in pages of 500.

- Rows with no index entry: `_advance_only`, as today. About 1,300 locked index writes, once. Acceptable, with
  no batching required. If the implementer batches, invariant 2 must still hold row by row.
- Entries already resolved in their queue file: `ALREADY`, so the outcome is recorded with no edit (§4).
- Entries whose queue entry is genuinely still open but whose relay row is answered (today's bug): applied.
  That is the point.
- Ack entries (`qid` absent) with no outcome: finalized once more, with identical text (D6). A Telegram
  "message is not modified" refusal is a logged warning, as any finalize failure is.

## 6. Listener: reconcile (D7)

A pass in the resident loop, at most once per `[questions_listen] reconcile_interval` (default `3600` s; `0`
disables it). It reuses the loop's existing scheduling style (see `retry_sync_pending` and
`SYNC_RETRY_INTERVAL_S`). It runs once on start-up after the first poll.

For each index entry with a `qid`, no `outcome`, and no `pending` record for its message id:

1. **Pick the client.** Use the feed whose fingerprint is `token_fp`. If the entry has none, try each feed: a 404
   means another installation's message, so try the next; the first non-404 answer gives the feed, and its
   `token_fp` is recorded. If every feed 404s, record `outcome = "missing"` and log once.
2. `GET /v1/messages/{id}/answer?wait=0`, through `RelayClient`, one call; not `wait_for_answer`'s loop.
3. By state:
   - **`answered`:** build a feed-shaped row (`id`, `answer_text` from the same rule as the relay's
     `_format_answer_rows`, `via`, `option_idx`, `answered_at`; plus `answer_seq` when present) and pass it to
     `process_answer`. Put the row builder in one helper, which §7 uses too.
   - **`cancelled` / `expired`:** record the outcome, with no queue write and no Telegram edit (the relay
     already rendered those).
   - **`open`:** nothing.
   - A network error: nothing, and try again next interval. It never raises into the loop.

Reconcile never moves a watermark: it is not a feed.

## 7. CLI: `claude-questions --apply-relay <id>` (R4)

`shell/claude-questions` gains `--apply-relay ID`:

- It loads the listener config, builds a `Listener`, and runs §6 steps 1–3 for that one message id, whether or not
  the index entry has an outcome.
  - **With an outcome:** it prints it and does nothing; `--force` processes the row anyway. Idempotence makes
    that safe.
  - **With no index entry:** it says so and exits non-zero.
- It prints the `process_answer` outcome (`applied`, `pending`, …) and the queue file it touched.
- It is safe while the listener runs: both the index and the store take their own locks.

## 8. The full option text (D8)

- **Listener:** `process_answer` passes the row's `option_idx` (may be `None`) down to `apply_answer`. `PendingApply`
  gains an optional `option_idx`, so a retry from `pending` resolves the same way.
- **Store:** `apply_answer(…, option_idx: int | None = None)`. When it is not `None`, the located entry's rendered
  `**Options:**` list has an item `option_idx + 1`, and that option's text starts with the label text the
  human saw (the label is `"<n>. " + option[:64]`; strip the `"<n>. "` prefix, compare after the store's own
  inline sanitising), the answer block's text becomes `"<n>. <full option>"`. Otherwise the given answer text
  is used, as today. The check matters because the queue file renders only non-empty sanitised options, so
  indices can shift.
- The finalize text uses the same resolved text (still capped by `_FINALIZE_TEXT_BUDGET`). So the store tells the
  listener which text it wrote: return it alongside the result, or expose a small store helper the listener
  calls first. Choose the smaller change, but keep queue-file parsing in the store (epic 23 invariant 5).
- Escaping is unchanged: the option text goes through the same answer-block rendering (invariant 11).

## 9. `on_applied` (D10; optional, not specified until P0-5 is decided)

Placeholder. The three choices are in state.md P0-5. Whatever is chosen must amend epic 23 invariant 8 in
writing and must never run a command taken from a file that git sync can change.

## 10. Rollout

1. Merge 51-01/51-02 (relay) and deploy: the deploy ships the whole `relay-server/` tree (51-08).
2. Merge 51-03…51-05 and the docs, then `./install.sh --yes` on h02 and on the workstation. Because of §3's
   matrix, steps 1 and 2 may happen in either order.
3. 51-08 verifies live.
