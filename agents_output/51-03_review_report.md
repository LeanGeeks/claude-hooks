# Review Report - 51-03 Listener: the answer cursor, recorded outcomes, `ALREADY`

## Verdict: PASS

No issues (0 BLOCKER, 0 HIGH, 0 MEDIUM, 0 LOW defects). Four non-blocking observations are listed under Code Quality Notes.

Compile: `py_compile` on the three changed modules and the test files is clean. Modules run in the foreground:
`unit_questions_listen` 129 OK, `store` 142 OK, `mcp` 62 OK, `git` 108 OK, `ops` 29 OK, `diagnostics` 53 OK.
I did not re-run the full 3157-test suite. The implementer reported it green, and I ran every module that imports the changed code.

## Completeness Check

- **`Index.seq_watermarks`, both cursors, mode per page, advance, monotonic:** met.
  - `poll_feed` sends `after` and `after_seq` on every poll (`questions_listen_lib.py` ~1205-1245). The mode comes from the rows (`_row_answer_seq`, `Feed.cursor`) and is diagnostic only.
  - `_advance_watermarks` (~1537) is called only inside `_terminal` and `_advance_only`, both within one `mutate_index`.
  - `set_feed_seq_watermark` is monotonic. Mutating it to unconditional makes `test_the_seq_watermark_never_moves_backwards` fail.
  - A missing seq watermark reads as 0.
- **Dataclass shape (architecture §4):** met.
  - `IndexEntry.outcome/closed_at/token_fp` default to `None`, parse via `_opt_str`, and are omitted from `to_dict` when `None`.
  - `Index.seq_watermarks` is keyed by feed fingerprint, parsed through `_int_map`, and absent loads as `{}`.
  - It is always written, with no top-level mirror.
  - HEAD's `IndexEntry.from_dict` and `Index.from_dict` read with `.get()` on known keys only (visible in the diff context), so they tolerate the new keys.
  - The implementer also loaded a new-format index through HEAD's code in `/tmp`.
- **Writers:** met.
  - `_terminal` records `applied`/`late` on success and none on failure. It does this in the same `mutate_index` as the pending change and both watermarks.
  - `_advance_only(outcome="acked")` marks an ack. A row with no index entry only advances the watermarks (`_mark_entry` is a no-op for a missing entry).
  - The MCP writes `token_fp=qll.token_fingerprint(dest.token)` at both `IndexEntry(...)` sites (`questions_mcp_lib.py` 710, 926). That is the fingerprint, never the token.
  - The listener fills `token_fp` only when the entry lacks one (`_mark_entry`).
- **Step 1b:** met. An entry with an outcome only advances the watermarks and returns `already`. It does not finalize, apply, or write `token_fp`.
- **`ApplyResult.ALREADY`:**
  - Met in the store: `_locate` returns it for an existing marker, and `apply_answer` passes it through.
  - The listener's only production consumer of `apply_answer` is `_apply`. It handles `ALREADY` explicitly as success with no finalize and outcome `applied`, and it no longer falls through to `not_found`.
  - `grep -rn ApplyResult` over non-test code shows no other consumer that treats it as an error.
  - `questions_git.run` passes the result through opaquely. `mark_dispatched` and `withdraw` pass no `message_id`, so they never see `ALREADY`.
- **`--status` and the status file:** met. `Feed.public` carries `seq_watermark` and `cursor`. `format_status` prints `seq_watermark=N` per feed, falls back to the index for a pre-51 status file, and also covers the never-polled branch.
- **Pending retries:** met. They are unchanged except that `_drop_pending(outcome=...)` records the outcome in the same write as the drop. An `already` result is dropped with outcome `applied`, with no finalize and no count.
- **Absent `[questions]` (epic 23 invariant 9):** met. `TestAbsentQuestionsNothingChanges` passes. The only index delta is the new `token_fp`, written when the questions MCP is in use.
- **Rollout matrix:**
  - New listener, old relay: `TestOldRelay` plus five `*OldRelay` subclasses re-run the apply, crash, missing-entry and ack classes. Polling is by id as today, the seq watermark stays 0, and no page repeats. Mutating the poll to send `after=0` fails three tests.
  - New listener, v6 relay: `TestAnswerCursor` and `TestMigrationReplay` cover it. The migration test has an index with no `seq_watermarks`, three resolved entries (one of them late), one open entry, and 600 foreign rows over two pages. The open entry is applied, the three resolved ones get `applied` with no finalize, and the late text is untouched. The seq watermark ends at 604, and a second replay makes no write and no edit.
  - Old listener, new relay: the implementer ran this against HEAD's listener in `/tmp`. I did not repeat it.
- **Incident test fails on the pre-change listener:** verified independently. I ran `git archive HEAD .claude` plus the new test file under `/tmp/rv53/pre`. The result was `AssertionError: 0 != 1 : the older question's answer was lost`.
- **A pre-51 index is upgraded in place:** met, via `TestMigrationReplay` asserting the file contents after polling, with no migration step.

## Scrutiny of the changed assertions (8 assertions, 7 tests)

All eight are required by locked D5/P0-4 and do not hide a regression.

- **Crash tests, `finalized=False` (2):** `test_crash_after_store_write_does_not_double_apply` and `test_crash_between_apply_and_patch_replays_exactly_once`.
  - This is the manager's ruling.
  - The other crash tests (index lookup, re-resolution, before-store-write, watermark advance, ack) still require exactly one finalize, outcome `applied`, and both watermarks moving only at `_terminal`. Crash tests now also assert `seq_watermark == 0` after the crash.
  - The helper replaced a vacuous `any(edit)` check with an exact-count check (1 or 0), so it is stricter than before.
  - Mutating `already` to finalize fails seven tests across the classes, so the no-finalize behaviour is pinned.
- **`test_replay_of_a_late_answer_does_not_duplicate_it`, `applied` to `already`:** this follows from the new return value. The late text is not overwritten, and the file is unchanged.
- **Store replay assertions (4) and git (1), `APPLIED` to `ALREADY`:** these are replays of the same message id. Fresh-apply tests are unchanged, and new tests pin `APPLIED` for a fresh entry and `LATE` for a withdrawn one.
- **`test_full_replay_from_zero_applies_nothing_twice` also resets `seq_watermarks`:** this is correct, because "watermark lost" means both cursors. Without it the v6 fake would not replay.
- **Fake relay and `_FeedClient`:** both gain `after_seq`. `_FeedClient` ignores it, which is an old relay with the real signature. Existing crash tests now pass `self.delivered(id)`, so rows carry `answer_seq`.

## Crash-recovery check beyond the ruling

I found nothing else that regressed.

- A crash before the queue write (resolve, `apply_answer`, or index lookup) still applies and finalizes exactly once on replay.
- A crash at `_terminal`'s `mutate_index` (after a finalize) replays as `ALREADY`, finalizes zero further times, and ends with one edit in total, plus outcome `applied` and both watermarks moved.
- Both watermarks and the outcome are written only in `_terminal`'s single locked write. The test patches `mutate_index` to crash and asserts both are 0.
- Crash-before-write and crash-after-finalize therefore behave as before. The crash-after-queue-write case is the only behaviour change of its kind on the `process_answer` path.

## Mutation testing

Backups are in `/tmp/rv53`. I restored by `cp`, never git. The final diff against backup is empty and `git status --short` is identical to the start.

- Caught:
  - seq advance removed (many tests, including the incident)
  - non-monotonic seq
  - step 1b disabled
  - finalize-on-`already`
  - `after=0` in the poll
  - `token_fp` overwrite
  - MCP `ask` fingerprint removed
  - MCP `notify` fingerprint removed
  - ack outcome removed
  - retry outcome removed
- Survived: letting `_mark_entry` overwrite an existing outcome. See observation 3.

## Code Quality Notes (observations, not defects)

1. **Pending-retry replays hit `ALREADY` too.** If an error is raised after the store write landed (for example, an `OSError` out of `apply_answer` after `os.replace`), the entry goes to `pending`. The later retry then gets `ALREADY`, so it does not finalize and records `applied`. `questions_git.run` documents that git does not raise, so this is a narrow path. It is the same D5/P0-4 trade-off as the manager's ruling, so it is not a regression to chase. It is not covered by the "only behaviour change" list, so mention it if that ruling is written down.
2. **A late answer replayed as `ALREADY` records `applied`, not `late`.** This is architecture §4 and the migration spec, because the store cannot tell the two apart. It is acceptable.
3. **Test gap, LOW:** nothing asserts that `_mark_entry` never overwrites an existing outcome (invariant 4). Step 1b makes the path hard to reach, and the mutation survives. A one-line unit test would pin it.
4. **Pending answer ending in the sidecar records no outcome.** My view is that this is correctly left for 51-04, not a 51-03 defect.
   - The architecture §4 vocabulary (`applied | late | acked | cancelled | expired | missing`) has no sidecar value, and 51-03 is bound to it.
   - Recording `applied` would be false, because the answer was not applied to the queue entry.
   - The consequence is that reconcile (51-04) will re-probe those entries, and a from-0 replay would re-pend and re-sidecar them. The sidecar is idempotent, so this is harmless.
   - 51-04 should exclude them, as state.md line 92 already says.
   - The remaining decision belongs to 51-04, so I raise it as a note and not as an issue.

## Questions for User

None.
