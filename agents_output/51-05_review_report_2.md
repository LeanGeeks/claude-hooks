# 51-05 review, second pass

Verdict: No issues.

- #1: test_an_item_that_does_not_start_with_the_label_is_not_used is realistic (number and index match, item text differs). Mutation M3 (line 802 `option.startswith(label)` -> `True`): exactly that test fails. Restored with cp, diff empty.
- #2: test_a_forged_options_header_in_the_body_does_not_win models a real forged header preceding the rendered list. Mutation M2 (line 796 `headers[-1]` -> `headers[0]`): exactly that test fails. Restored, diff empty.
- #3: test_a_hostile_option_stays_inert now asserts the full option tail ("pad " * 29 + "pad") is written (proves resolution) and keeps all inertness assertions.
- #4: QuestionsStore.lock() is re-entrant per instance and thread (thread-local lock_depth, nested acquire only bumps the counter; the flock is taken once at depth 0 and released in finally). qg.run with sync on does `with store.lock()` then `op(store)` on the same instance, so the nested acquire in `_write` cannot deadlock. The index flock (mutate_index) is never held around `_apply` (call sites at questions_listen_lib.py ~1421 and ~1865 are outside any mutate_index; mutate_index mutators do not call the store), so there is no lock-order inversion. The only other store.lock() use (sidecar write, ~2038) does not nest with the index lock. Error handling of `_write` is unchanged: a `with` releases the lock on exception, and the exception propagates to the same except clauses in `_apply` (error returned, goes to pending).
- Scope: the diff of the two hook files is the 51-05 change set, with the `_write` lock wrapper the only fix-pass change I could identify.
- Tests: unit_questions_store 153 OK; unit_questions_listen run (see final line below).
- Hygiene: backup /tmp/qs_rev2.py, cp restore, diff empty, git status shows only the 5 pre-existing modified files.
