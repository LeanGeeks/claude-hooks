# 51-05 fix report

Full suite: 3219 tests, OK (skipped=2). It was 3217 before; the 2 new tests account for the difference.

## #1 (MEDIUM) label-mismatch guard
Added `test_an_item_that_does_not_start_with_the_label_is_not_used` in `tests/test_unit_questions_store.py`. The label number matches `option_idx+1` and item 2 exists, but its text differs. The test asserts that the label is written, that `resolve_answer_text` returns the label, and that the other option's text is absent.
- Mutation M3 (`if option.startswith(label)` replaced by `if True`): this test FAILS, and it is the only failure. Restored.

## #2 (MEDIUM) last-Options-header rule
Added `test_a_forged_options_header_in_the_body_does_not_win`. The body contains `**Options:**\n2. <label prefix> FORGED`, and the entry also has a real Options list. In a rendered frame the real list always comes after the body, so the forged header does precede the real one. The test therefore models a real attack, and `FORGED` must not appear in the answer block.
- Mutation M2 (`headers[-1]` replaced by `headers[0]`): this test FAILS, and it is the only failure. Restored.

## #3 (LOW) hostile option
`test_a_hostile_option_stays_inert` now also asserts that the written block contains the full option tail (`"pad " * 29 + "pad"`), so resolution is proven. The inertness assertions are unchanged. I did not run a separate mutation for this one.

## #4 (LOW) double lock
The lock is safe to take in `_write`:
- `QuestionsStore.lock()` is re-entrant per store instance and thread, using a depth counter on a thread-local.
- `qg.run` (questions_git.py ~1014) holds `store.lock()` when sync is on, and calls `op(store)` with the same instance. The nested acquire only bumps the counter, so there is no deadlock.
- With sync off, `qg.run` calls `op(store)` directly. `_write` now takes the lock itself.

`_write` in `.claude/hooks/questions_listen_lib.py` now wraps resolve and apply in `with s.lock():`. Both calls see the same file whether or not sync is on.

## #5
No fix needed. The correct count for the original task is 17 new tests; this fix adds 2 more.

## Mutation hygiene
I backed up `questions_store.py` to `/tmp/qs_backup.py`, restored it with `cp` after each mutation, and the diff against the backup was empty. `git status --short` showed only the expected modified files. The state.md change was already there at the start and I did not touch it.
