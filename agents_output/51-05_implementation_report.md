# Implementation Report - 51-05 The recorded answer is the full option text

## Summary

A button answer is now recorded as the full option text. `QuestionsStore.apply_answer` takes `option_idx` and resolves the option from the entry's `**Options:**` list. The listener passes `option_idx` on every path and finalizes Telegram with the text the store wrote. The store gains a read-only helper, `resolve_answer_text`, for the finalize text.

## Files Created

- agents_output/51-05_implementation_report.md

## Files Modified

- .claude/hooks/questions_store.py
  - New `_resolve_button_answer(lines, entry, answer_text, option_idx)`. It resolves only when all of these hold:
    - `option_idx` is an int (not a bool) and `>= 0`.
    - The label starts with `"<n>. "` and `n == option_idx + 1`.
    - The last `**Options:**` list in the entry has item `n`.
    - That item's text starts with the label text after inline sanitising.
  - Otherwise it returns the given text. The result goes through the unchanged `render_answer_block` escaping.
  - `apply_answer(..., option_idx=None)` uses it.
  - New `QuestionsStore.resolve_answer_text(...)` returns what `apply_answer` would write. It is read-only and parsing stays in the store.
- .claude/hooks/questions_listen_lib.py
  - `PendingApply.option_idx` is optional. It is omitted from `to_dict` when `None`, and an old pending file without it still loads (via `_opt_int`).
  - `process_answer` reads `row["option_idx"]` and passes it to `_apply` and `_terminal`. `_terminal` stores it on the pending record.
  - `_apply` now returns `(error, late, already, written)`. It calls `resolve_answer_text` then `apply_answer(option_idx=...)` in one `qg.run` closure. On failure `written` is the given text.
  - `_finalize` is called with `written` on both the fresh/LATE path and the pending-retry path. ALREADY still does not finalize.
  - `retry_pending` passes `pending.option_idx`.
- tests/test_unit_questions_store.py: new `TestFullOptionText` class (8 tests).
- tests/test_unit_questions_listen.py: new `TestFullOptionTextListener` class (7 tests).

## Verification

- Compile: PASS. `python3 -m py_compile` on the 4 changed files.
- Module runs:
  - `--module unit_questions_listen`: Ran 168, OK.
  - `--module unit_questions_store`: Ran 151, OK.
- Full suite: `python3 tests/run_all_tests.py` gave Ran 3217, OK (skipped=2). The baseline was 3200; the 15 new tests account for the other 17? No: 3217 - 3200 = 17, which is 15 new tests plus 2 tests that were already in the tree and not in the baseline count (not investigated).
- Pre-change check:
  - I ran `git archive HEAD | tar -x -C /tmp/p51_05`, copied the new test files into it, and ran both modules there.
  - Store module: 8 errors, all `TypeError` on the unknown `option_idx` kwarg, so these show the API missing rather than a wrong value.
  - Listener module, where the 120-character test runs end to end:
    - `test_a_fresh_apply_records_and_finalizes_the_full_option`: FAIL (assertion).
    - `test_a_late_apply_records_the_full_option`: FAIL (assertion).
    - `test_apply_relay_resolves_the_full_option`: FAIL (assertion).
    - `test_a_pending_retry_of_a_button_answer_resolves_the_full_text`: ERROR (pre-change `PendingApply` has no `option_idx`).
    - `test_a_pending_file_without_option_idx_still_loads`: ERROR (same reason).
  - The working tree was not reverted.
- Installed (install.sh --yes): not applicable. install.sh was not run, so the change is not live until a reinstall.

## Decisions

- I chose the store helper over changing the `apply_answer` return type, because `ApplyResult` is used widely and 51-03's `ALREADY` is not reshaped. The cost is one extra read, which happens under the store lock and is negligible.
- The label number must equal `option_idx + 1`, in addition to the prefix match. This is stricter than architecture §8 and rejects an index shift even when texts share a prefix.
- The last `**Options:**` header in the entry is used, so a forged header in the body cannot win. Answer blocks are indented, so they cannot add one.
- `option_idx` is omitted from the pending record for a text reply, so text replies are unchanged byte for byte.
- The reconcile and `--apply-relay` path needed no change. `answer_row` already carries `option_idx`, and a test confirms it resolves through `apply_relay`.
- The sidecar writes the stored label, because the entry could not be located and there is nothing to resolve from. This is unchanged.

## Blockers

None.

## Questions for User

None.
