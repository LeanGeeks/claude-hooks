# Review Report - 51-05 The recorded answer is the full option text

## Verdict: PASS

No BLOCKER or HIGH issues. There are 2 MEDIUM and 3 LOW findings. All are test-coverage or hardening gaps. The behaviour is correct on every path I traced.

## Completeness Check

Verification:
- `py_compile` passes on the 4 changed files.
- `--module unit_questions_listen`: 168 OK.
- `--module unit_questions_store`: 151 OK.
- Full suite, run by me in the foreground: **Ran 3217, OK (skipped=2)**.

### Scope

| Scope bullet | Result |
|---|---|
| `process_answer` passes `option_idx`; `PendingApply` carries it as an optional field | Done. `_opt_int` reads the row. `_terminal` stores it on the pending record. `retry_pending` passes `pending.option_idx`. |
| `apply_answer(…, option_idx=None)` resolves the full option when item n exists and starts with the label | Done. This matches architecture §8: `apply_answer` itself resolves. |
| Finalize text uses the text actually written | Done, with the gap in issue 4. |
| Text replies byte-identical | Done. `option_idx` is omitted from `to_dict` when `None`. The store path returns `answer_text` unchanged. Tested. |
| No change to relay, button labels or frame format | Confirmed from the diff. |

### Tests

| Required test | Result |
|---|---|
| 120-character option answered by button | Present. Store and listener. |
| Mismatch writes the label | Present, but see issue 1. |
| Out of range, or no Options list | Present. Out-of-range covers `4`, `-1` and `True`. |
| Hostile option stays inert | Present, but see issue 3. |
| Pending retry resolves the full text | Present. |
| Text reply unchanged | Present. |

### Done when
The hooks suite is green.

## Focus-point findings

**Correctness gap between the helper and the write.**
- In a sync mode (`commit` or `push`), `qg.run` holds `store.lock()` for the whole transaction. The lock is re-entrant, so `resolve_answer_text` and `apply_answer` run in one critical section. Both use `_locate` and the same `lines`, so the text is identical.
- `op` may be re-called per push attempt. `written[0]` is reassigned each time, so the last attempt wins and matches what was written.
- With sync off, the lock is taken twice (see issue 4).
- Paths traced:
  - Fresh APPLIED and LATE: `_locate` returns APPLIED for both, and the status flip touches only the heading, never Options.
  - ALREADY: both return the label, and there is no finalize.
  - Pending retry: `option_idx` comes from `PendingApply`.
  - Reconcile and `--apply-relay`: they share the row builder. I ran the mutation M7 (the store ignores resolution) and 4 listener tests fail, `apply_relay` included.

**Matching rule.**
- The extra rule that the label number equals `option_idx + 1` is acceptable. It is stricter than §8, only ever falls back to the label, and is covered by a test. M1, which removes it, fails 1 test.
- The `sanitise(opt[:64])` versus `sanitise(opt)[...]` prefix relation holds. This covers leading and trailing whitespace, a control character and a `\r\n` split at the 64-character boundary.

**Last `**Options:**` header.**
- The frame renders body, then Options, then Routed-to (`compose_entry`). A body therefore comes before the real list, so a forged header in a created entry cannot come later.
- Answer blocks are indented four spaces by `escape_answer_text`, so they cannot add a column-0 header.
- I probed this directly. A forged header in the body loses to the real list, and a trailing forged list whose item does not extend the label is rejected.
- The only way a later header could win is a hand-edit that appends a header after the real list, and the winning item must still start with the label. That is acceptable.
- No test covers this rule (issue 2).

**Hostile text and budget.**
- The resolved text goes through the unchanged `render_answer_block` escaping.
- The listener test asserts the finalize body is at most `_FINALIZE_TEXT_BUDGET + 200`, and `_finalize_text` still truncates.
- An old pending file without `option_idx` loads. A test confirms it.

**The 120-character test fails on pre-change code.**
- M7 (the store ignores resolution) makes the store 120-character test fail.
- It makes 4 listener tests fail: fresh, late, `apply_relay` and pending retry.
- The implementer's `git archive` run is consistent with this.

## Test count (3200 to 3217)

- 17 tests were added, not 15.
- Store: 142 to 151 test defs, which is +9 (the `TestFullOptionText` class has 9, not 8).
- Listener: 142 to 150 test defs, which is +8 (`TestFullOptionTextListener` has 8, not 7).
- 3200 + 17 = 3217. There is no unexplained +2.
- The new classes subclass `ListenerTestCase` and `StoreTestCase` directly, so no old-relay subclass re-runs inherited tests.
- The implementer's report miscounted (8+7) and then invented a "2 tests already in the tree" explanation, which is wrong. Report text only.

## Mutation results

Backups were restored with `cp`. The restored files diff clean against the backups, and `git status --short` shows only the 5 expected modified files.

| # | Mutation | Result |
|---|---|---|
| M1 | Drop the label-number check | Caught (1 failure) |
| M2 | Use the first `**Options:**` header instead of the last | **Survived** |
| M3 | Drop the `option.startswith(label)` check | **Survived** (store and listener) |
| M4 | Fresh-path finalize uses `answer_text` | Caught (3 failures) |
| M5 | Retry passes `None` instead of `pending.option_idx` | Caught |
| M6 | Retry finalize uses `pending.answer` | Caught |
| M7 | The store ignores resolution | Caught (store 1, listener 4) |
| M8 | `existing.option_idx = option_idx` removed in `_terminal` | Survived. This is near-equivalent, because the same row yields the same value. |

## Issues

1. **MEDIUM - tests/test_unit_questions_store.py (`TestFullOptionText`): the "option does not start with the label" guard is untested.**
   - The spec requires a mismatch test: an `option_idx` whose option does not start with the label. The two tests that look like it are caught by other guards:
     - `test_a_mismatched_option…` uses `option_idx=0` with a label `"2. …"`, so the label-number check rejects it first.
     - `test_empty_options_shift…` has no item 2 in the list, so the lookup misses.
   - M3 (always accept the item) leaves all 319 tests in both modules green.
   - Fix: add a test where the number matches and item n exists but its text differs. For example, options `["first", "alpha long…"]`, label `"2. beta…"` and `option_idx=1`. Assert the label is written and returned by `resolve_answer_text`.

2. **MEDIUM - tests/test_unit_questions_store.py: the "last `**Options:**` header" rule has no test.**
   - M2 survives. The implementer's stated rationale (a forged header in the body cannot win) has no regression guard.
   - Fix: add a test whose `body` contains `**Options:**\n2. <label prefix> FORGED` and which also has a real Options list. Assert the real text is written.

3. **LOW - tests/test_unit_questions_store.py (`test_a_hostile_option_stays_inert`): the test does not assert that resolution happened.** It would pass with the label written. Add an assertion that the written block contains the full hostile text, for example the trailing `pad` run. As a result it checks inertness of the label, not of the resolved text.

4. **LOW - .claude/hooks/questions_listen_lib.py `_write` (about 1508) and .claude/hooks/questions_store.py `resolve_answer_text`: the lock is taken twice when `[questions] sync` is off.**
   - With sync off, `qg.run` calls `op(store)` without holding the lock. `resolve_answer_text` and `apply_answer` each take the lock separately. A non-locking external edit to the Options list between them could make the Telegram text differ from the file.
   - With sync on there is no gap. The window is microseconds and needs a hand-edit of the option text, so this is a theoretical risk.
   - Optional fix: wrap `_write`'s body in `with s.lock():`. The lock is re-entrant.

5. **LOW - agents_output/51-05_implementation_report.md: test count is wrong.** It says 15 new tests and "2 already in the tree". The correct figure is 17 new tests. This is documentation only.

## Questions for User

None.
