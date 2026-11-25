# 51-03 — Listener: the answer cursor, recorded outcomes, `ALREADY`

**Status:** todo · **Depends on:** 51-01 (the client's `after_seq` parameter)
**Read first:** [brd.md](./brd.md) D3–D6 · [architecture.md](./architecture.md) §3, §4, §5 · state.md P0-2…P0-4,
invariants 2, 4, 5 · `tasks/23_async_questions/state.md` invariants 2, 3, 5 ·
`.claude/hooks/questions_listen_lib.py` (whole file: `Index`, `IndexEntry`, `PendingApply`, `feed_watermark`,
`set_feed_watermark`, `poll_feed`, `process_answer`, `_apply`, `_terminal`, `_advance_only`, the status file) ·
`.claude/hooks/questions_store.py` `ApplyResult`, `apply_answer`, `_locate` ·
`questions-mcp/questions_mcp_lib.py` (both `add_message_entry` call sites)

## Scope

- **`Index.seq_watermarks`** and the poll/advance rules of architecture §3: both cursors sent, mode detected per
  page, both watermarks advanced in the row's terminal write, both monotonic. A missing seq watermark means `0`.
- **`IndexEntry.outcome` / `closed_at` / `token_fp`** (architecture §4). They are optional on read and omitted
  when `None`; an index written by today's code still loads, and one written by this code still loads in
  today's `from_dict` (it ignores unknown keys; verify it does).
- **Writers:**
  - `_terminal` (success → `applied`/`late`);
  - `_advance_only` for an ack (`acked`). Not for a row with no index entry: there is no entry to mark;
  - the questions MCP records `token_fp` at creation, for both `ask` and `notify`;
  - the listener records `token_fp` from the carrying feed when an entry lacks one.
- **`process_answer` step 1b:** an entry with an outcome is skipped; the watermarks advance and nothing else
  happens.
- **`ApplyResult.ALREADY`** in the store, and its handling in `_apply` (success, no finalize, outcome `applied`).
  Check every `ApplyResult` consumer (`grep -rn ApplyResult`) so none treats `ALREADY` as an error.
- **`--status`** and the status file show the seq watermark per feed.
- **`pending` retries are unchanged** except that a successful retry also records the outcome.

## Tests

`tests/test_unit_questions_listen.py`, `tests/test_unit_questions_store.py`, `tests/test_unit_questions_mcp.py`:

- **The fake relay client** gains an answer log in answer order, `after_seq` support, and a switch that makes it
  behave like an old relay (ignores `after_seq`, rows without `answer_seq`). It allows answering in any order
  with polls in between. Today's fake never does this; say in the report what you changed.
- **The incident, end to end:** two queue questions A < B; B answered and polled; A answered and polled. Both
  entries are applied, against the new-relay fake.
- **Old relay** (the matrix row "new listener, old relay"): polling is by `after` exactly as today, the seq
  watermark stays 0, the id watermark advances, and no page is ever replayed twice.
- **Migration replay:** an index with no `seq_watermarks`, three already-resolved queue entries (one of them a
  late answer), one entry still open with its answer on the relay, and 600 foreign answered rows (two pages).
  - Assert the open one is applied.
  - Assert the resolved ones get outcome `applied` with **no** finalize call, and the late answer's Telegram
    text is not overwritten.
  - Assert the foreign rows are skipped, and the seq watermark ends at the last row's `answer_seq`.
- **A second replay** from 0 makes no store write and no relay edit.
- **Crash safety:** a failure injected between apply and `_terminal` leaves both watermarks unmoved, so the row
  replays (the existing invariant-2 tests, extended to the seq watermark).
- **Store:** `apply_answer` on an entry already citing the message id returns `ALREADY`; on a fresh open entry
  `APPLIED`; on a withdrawn entry `LATE`. The existing tests are unchanged.
- **MCP:** `ask` and `notify` write `token_fp` (the fingerprint, never the token) into the index entry.
- **Absent `[questions]`, nothing changes** (epic 23 invariant 9).

## Done when

- The hooks suite is green and the new incident test fails on the pre-change listener (report how).
- An index written before this task loads, works, and is upgraded in place by ordinary operation, with no
  migration step and no manual edit.
