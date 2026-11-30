# 51-01 — Relay: the answer sequence and the `after_seq` feed

**Status:** ready · **Depends on:** —
**Read first:** [brd.md](./brd.md) §2, D1, D2 · [architecture.md](./architecture.md) §1 · state.md invariants 1, 3 ·
`relay-server/relay_server/db.py` (`MIGRATIONS`, the fresh DDL) · `relay-server/relay_server/app.py`
`get_answers` (`:1178`), `_format_answer_rows` (`:1290`), `_record_answer` (`:1415`), `_finalize_group_if_complete`
(`:1796`) · `relay-server/relay_server/client.py` `get_answers`, `wait_for_answer` ·
`relay-server/relay_server/models.py` `AnswerResponse`

## Scope

- **Schema v6:** the `answer_seq` column, the partial unique index, the feed index, the allocation trigger and
  the backfill, exactly as architecture §1 gives them. The same objects go in the fresh-schema DDL.
- **`GET /v1/answers`:** optional `after_seq`; `answer_seq` ordering and filter when present; today's query when
  absent; `answer_seq` on every row. The fast path and the parked re-fetch use the same predicate.
- **`GET /v1/messages/{id}/answer`:** `AnswerResponse` gains optional `answered_at` and `answer_seq`.
- **`RelayClient.get_answers(after=0, wait=0, after_seq=None)`:** `after_seq` is sent only when not `None`. Update
  the docstring, which today tells callers to page by advancing `after`.
- **No Python code assigns `answer_seq`.** The two writers (`_record_answer`'s `UPDATE`, the group flip) are not
  edited for this; the trigger covers them.

## Tests

In `relay-server/tests/test_answer_feed.py` unless a better home exists:

- **The incident:** ask A, then B; answer B; poll with `after_seq=0` and keep the cursor; answer A; poll with that
  cursor. A is returned.
- The same with both answers before one poll: the page is in answer order (B, A).
- **The group path:** a grouped set finalized by its last tap gets one distinct `answer_seq` per member, and the
  feed returns all of them after the cursor taken before the flip.
- **The escalated-copy path:** answering an escalated copy answers the parent, which gets an `answer_seq` above
  every row answered before it, though its id is lower.
- **Without `after_seq`:** the rows and order are identical to today's (invariant 3). Keep the existing ordering
  test passing unchanged.
- **Migration v5 → v6:** on a locally-built v5 database with answered rows whose `answered_at` order differs from
  their id order, the backfill numbers them 1..n in `(answered_at, id)` order. A fresh v6 schema and a migrated
  one have identical tables, indexes and triggers. Follow `test_v3_migrates_to_v4_cleanly` /
  `test_v3_to_v4_and_fresh_schemas_identical`.
- **Backfill speed:** 10,000 answered rows migrate in under 5 s.
- **Stability:** a duplicate `answer_seq` is refused by the unique index, and a later `UPDATE` of an answered
  row's other columns (e.g. `render_dirty`) leaves its `answer_seq` unchanged.
- `AnswerResponse` for an answered message carries `answered_at` and `answer_seq`; for an open one, neither.
- `RelayClient.get_answers` without `after_seq` sends exactly `after` and `wait`.

## Done when

- The relay suite is green, with the new tests failing on the pre-change code (say so in the report: which test,
  and how it failed).
- No deploy. That is 51-08.
