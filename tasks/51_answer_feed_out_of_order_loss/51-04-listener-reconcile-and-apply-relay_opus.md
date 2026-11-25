# 51-04 — Listener: the reconcile pass and `claude-questions --apply-relay`

**Status:** todo · **Depends on:** 51-03
**Read first:** [brd.md](./brd.md) R3, R4, D7 · [architecture.md](./architecture.md) §6, §7 · state.md invariants 4, 5 ·
`.claude/hooks/questions_listen_lib.py` (the resident loop, `retry_sync_pending`, `load_listen_config` and the
`[questions_listen]` keys) · `shell/claude-questions` · `relay-server/relay_server/client.py`

## Scope

- **Reconcile** (architecture §6): the interval key `[questions_listen] reconcile_interval` (seconds, default
  3600, `0` disables), one run after the first poll, then once per interval. It never raises into the loop.
  - It selects entries with a `qid`, no `outcome`, and no `pending` record.
  - It picks the client by `token_fp`, or by probing each feed (404 → next; all 404 → `missing`).
  - It makes one `wait=0` call per entry.
  - By state: `answered` goes through `process_answer` via the shared row builder; `cancelled`/`expired` are
    recorded; `open` and network errors do nothing.
  - It moves no watermark.
- **The row builder:** one helper turning an `AnswerResponse` (state, answer dict, `answered_at`, `answer_seq`)
  into a feed-shaped row. Its `answer_text` follows the relay's `_format_answer_rows` rule (`label` or `text`).
  Against an old relay with no `answered_at` in the response, fall back to the listener's `_now_iso()` as
  `process_answer` already does.
- **`--apply-relay ID [--force]`** in `shell/claude-questions` (architecture §7): with an outcome recorded, print
  it and do nothing unless `--force`; with no index entry, exit non-zero. Print the outcome and the queue file.
  Add it to the usage text.
- **`--status`:** the time of the last reconcile and its counts (probed, applied, recorded, missing).

## Tests

`tests/test_unit_questions_listen.py` and the CLI's tests (find where `shell/claude-questions` is tested; add
there):

- **The net works without the cursor:** a fake relay whose feed never returns a row (simulating any future feed
  defect) while the per-id endpoint says `answered`. One reconcile applies the entry and records `applied`.
- `cancelled` and `expired` are recorded with no queue write and no edit.
- An entry with an outcome or a `pending` record is not probed.
- **Feed probing:** an entry with no `token_fp` on a two-feed listener, where the first feed 404s. The second feed
  is used and `token_fp` is recorded. With every feed 404ing, the outcome is `missing` and the entry is not
  probed again.
- A relay error on one entry does not stop the pass and does not raise.
- The pass runs on its interval and not more often (patched clock), and `0` disables it.
- **`--apply-relay`:**
  - applies an open entry whose answer the feed skipped;
  - is a no-op on an entry with an outcome, and processes it with `--force` with no double write (idempotent);
  - exits non-zero for an unknown id;
  - works while a `Listener` holds the same index (the locks, not a mock of them).

## Done when

- The hooks suite is green.
- Reconcile is described in the listener's module docstring next to the feed, with its interval and its limits:
  it covers index entries only, not rows the index never knew.
