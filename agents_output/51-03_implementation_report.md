# Implementation Report - 51-03 Listener: the answer cursor, recorded outcomes, `ALREADY`

## Summary

The listener now sends both cursors on every poll (`after=<id wm>&after_seq=<seq wm or 0>`). It tells which relay it is talking to, page by page, from whether the rows carry `answer_seq`. Both watermarks advance, monotonically, in the same locked write that records the row's terminal outcome. `IndexEntry` gains optional `outcome`/`closed_at`/`token_fp` and `Index` gains `seq_watermarks`, all shaped exactly as architecture §4 says. `process_answer` step 1b skips any entry that already has an outcome. The store's new `ApplyResult.ALREADY` is handled as success with no finalize and a recorded outcome of `applied`. The questions MCP records `token_fp` for `ask` and `notify`.

## Files Created

- none (apart from this report)

## Files Modified

- `.claude/hooks/questions_store.py`
  - `ApplyResult.ALREADY = "already"`.
  - `_locate`'s existing-marker branch returns it.
  - `apply_answer` passes it through, and its old `entry is None → APPLIED` branch is gone because it is now unreachable.
- `.claude/hooks/questions_listen_lib.py`
  - Data shapes:
    - `IndexEntry.outcome/closed_at/token_fp` default to `None` and are omitted from `to_dict` when `None`.
    - `ENTRY_OUTCOMES`.
    - `Index.seq_watermarks` is always written and optional on read; a shared `_int_map` parses both maps.
    - `feed_seq_watermark` / `set_feed_seq_watermark`, monotonic.
  - Polling and processing:
    - `poll_feed` sends both cursors and sets `Feed.cursor` (`answer_seq`|`id`) for each non-empty page.
    - `process_answer` has a new step 1b. It returns `already` both for 1b and for a store `ALREADY`.
    - `_apply` now returns `(error, late, already)` and handles `ALREADY` explicitly.
  - Writes:
    - New helpers: `_advance_watermarks` (both cursors) and `_mark_entry` (never overwrites an outcome or a recorded `token_fp`).
    - `_terminal` records `applied`/`late` on success plus `token_fp` whether or not the apply succeeded, all in its single `mutate_index`.
    - `_advance_only(outcome="acked")` marks an ack. A row with no entry, and 1b, only advance the watermarks.
    - `retry_pending` records the outcome in the same write as the drop (`_drop_pending(outcome=…)`). A sidecar drop records none, and a retry that gets `already` does not finalize.
  - Status: `Feed.public` gains `seq_watermark` and `cursor`. `format_status` prints `seq_watermark=N` (falling back to the index for a pre-51 status file) and `cursor=`.
  - Module docs and invariant notes updated.
- `questions-mcp/questions_mcp_lib.py`: both `IndexEntry(...)` call sites, `ask` §6 and `notify` ack, pass `token_fp=qll.token_fingerprint(dest.token)`.
- `tests/test_unit_questions_listen.py`: fake relay, new tests and 4 adjusted existing tests (see Decisions).
- `tests/test_unit_questions_store.py`: new `TestApplyResultAlready` (5 tests); 4 existing replay assertions now expect `ALREADY`.
- `tests/test_unit_questions_mcp.py`: new `TestIndexTokenFingerprint` (3) and `TestAbsentQuestionsNothingChanges` (3).
- `tests/test_unit_questions_git.py`:
  - `_FeedClient.get_answers` accepts `after_seq` and ignores it, so it behaves as an old relay with the real client's signature.
  - One replay assertion now expects `ALREADY`.

### What changed in the fake relay client (`FakeRelayClient`)

- `rows` is now an **answer log in answer order**. A row's `answer_seq` is its position + 1, unless the row sets one. `answer(row)` appends "answered now", so a test can answer in any order and poll in between.
- **v6 mode** (the default):
  - With `after_seq`, it returns rows with `answer_seq > after_seq`, in seq order, capped at 500.
  - Without `after_seq`, it returns the id-ordered feed, as before.
  - Every row carries `answer_seq`.
- **`old_relay=True`**: ignores `after_seq`, pages by id and strips `answer_seq`. `ListenerTestCase.OLD_RELAY` switches it on per class.
- `get_calls` keeps its old `(after, wait)` shape. A new `polls` list records every argument.

## Verification

- Compile/import: PASS (`python3 -m py_compile` on the three changed modules and four test files; all modules import under the suite).
- Tests, per module (`python3 tests/run_all_tests.py --module <m>`):

  | Module | Before | After |
  |---|---|---|
  | `unit_questions_listen` | 83 | 129 OK |
  | `unit_questions_store` | 137 | 142 OK |
  | `unit_questions_mcp` | 56 | 62 OK |
  | `unit_questions_git` | 108 | 108 OK |
  | `unit_questions_ops` | 29 | 29 OK |
  | `unit_questions_diagnostics` | 53 | 53 OK |

- Full suite: `python3 tests/run_all_tests.py` → `Ran 3157 tests in 518.915s`, `OK (skipped=2)`, exit 0. That is 57 more tests than the baseline: listen +46, store +5, mcp +6. Note the harness moved this foreground run to the background after 180 s; I waited for it to finish and did not poll it (baseline `Ran 3100 … OK (skipped=2)`).
- **The incident test fails on the pre-change listener:**
  - Method:
    - `git archive HEAD .claude/hooks .claude/bin | tar -x -C /tmp/51-03-prechange`, confirmed byte-identical to `git show HEAD:.claude/hooks/questions_listen_lib.py`.
    - Copied the new `tests/test_unit_questions_listen.py` to `/tmp/51-03-prechange/tests/`. The test file's `_HOOKS` is relative to itself, so it imports HEAD's listener and store; I confirmed the imported module has no `feed_seq_watermark`.
    - Ran `python3 -m unittest test_unit_questions_listen.TestAnswerCursor.test_the_incident_an_older_question_answered_after_a_newer_one`.
  - Result: `AssertionError: 0 != 1 : the older question's answer was lost`.
  - The working tree was never reverted.
- **Matrix row "old listener, v6 relay"** (same /tmp tree, HEAD listener against the v6 fake): TestApplyPipeline, TestFailureRouting, TestFeedBehaviour, TestPendingRetries, TestLateAnswer and TestAckNotifications all pass (29 tests). The only exception is the one assertion this task changed from `"applied"` to `"already"`. The other matrix rows:
  - New listener, old relay: `TestOldRelay` and the five `*OldRelay` subclasses, which re-run the whole apply/crash/missing-entry/ack/watermark classes against an old relay.
  - New listener, v6 relay: `TestAnswerCursor` and `TestMigrationReplay`.
- **Today's `from_dict` ignores the new keys:**
  - The new code wrote an index with `outcome`/`closed_at`/`token_fp` on a queue entry and on an ack entry, plus `seq_watermarks`.
  - HEAD's `read_index` (from the /tmp copy) loaded it without error: same qids, `watermark`, `watermarks`. HEAD's `from_dict` only `.get()`s the keys it knows.
  - Caveat: if HEAD's code then *writes* that index, it drops the new keys. A downgrade-then-upgrade therefore replays from `after_seq=0`, which is safe (1b/`ALREADY`).
- **A pre-51 index is upgraded in place** by ordinary operation. `TestMigrationReplay` writes today's JSON shape by hand and asserts that, after polling, the file holds `seq_watermarks`, outcomes and `token_fp`. No migration step.
- Installed (install.sh --yes re-run): no. Not required, and forbidden by the brief.

### `ApplyResult` consumers checked (`grep -rn ApplyResult`)

- `questions_listen_lib._apply`, the only production caller of `apply_answer`: `ALREADY` is now handled explicitly (success, no finalize, outcome `applied`, no `last_applied`). Before this change it would have fallen through to `not_found`.
- `questions_git.run`: passes the op's result through opaquely, so no change was needed.
- `questions_mcp_lib` step 7, `mark_dispatched`: the result is ignored, and it can never be `ALREADY` (no `message_id` reaches `_locate`).
- `QuestionsStore.mark_dispatched` and `withdraw`: call `_locate` without `message_id`, so they never see `ALREADY`.
- Tests: `test_unit_questions_store.py`, `test_unit_questions_git.py`. `shell/claude-questions` and `questions_ops.py` do not use it.

## Decisions

- **The crash-replay behaviour changed (2 existing tests adjusted).** `ALREADY` means no finalize (D5, P0-4). So a kill -9 *after the queue write but before the first finalize* now replays as `already`: the ✅ PATCH never happens, and the relay's `render_dirty` cleanup sweep still clears `#unanswered`, as the `_finalize` docstring already relied on. `test_crash_after_store_write_does_not_double_apply` and `test_crash_between_apply_and_patch_replays_exactly_once` now assert `finalized=False`. All other crash tests assert exactly one finalize and the `applied` outcome. The migration path cannot be told apart from a crash replay, and the spec forbids finalizing there.
- **`process_answer` returns `"already"`** for 1b and for a store `ALREADY`, a new value alongside skipped/acked/applied/pending. As a result, `test_replay_of_a_late_answer_does_not_duplicate_it` now expects `"already"`.
- **Store replay assertions** (4 in the store tests, 1 in the git tests) asserted `APPLIED` on a replay of the same message id. They now assert `ALREADY`. That is what D5 requires; tests on fresh applies are unchanged.
- `test_full_replay_from_zero_applies_nothing_twice` now resets `seq_watermarks` too ("watermark lost" means both cursors). Otherwise the v6 fake would not replay at all.
- The existing crash tests pass the row as the relay delivers it (`self.delivered(id)`, which carries `answer_seq` in v6 mode) and assert the seq watermark too. They also run against an old relay through the subclasses.
- **What records `token_fp`:** `_terminal`, on success or failure, and the ack write. A step-1b skip records nothing ("nothing else happens"). It never overwrites a recorded value.
- `Feed.cursor` is diagnostic only. Processing does not depend on the mode; rows are processed in the order the relay returns them.
- `retry_pending`'s return value does not count an `already` as applied; the entry is still dropped with outcome `applied`.

## Blockers

None.

## Questions for User

1. Confirm the trade-off in the first Decision: after this change, a crash between the queue write and the first finalize leaves the Telegram message without its ✅ text. The relay sweep still removes the tag. It follows from the locked D5 / P0-4.
2. Note for 51-04, not decided here: a sidecar drop records no outcome, because the `ENTRY_OUTCOMES` vocabulary has no `sidecar`. So reconcile will re-probe such entries hourly: re-pend, then an idempotent sidecar. Harmless, but 51-04 may want to exclude them.
