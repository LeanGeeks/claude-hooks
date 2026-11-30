# Fix Report - 51-07

- MEDIUM (weak docs tests): added `_section` helper and `test_async_questions_md_values_match_code` in tests/test_unit_questions_diagnostics.py. It asserts, inside the reconcile / on_applied / --apply-relay sections, the documented default, the minimum, the refused-value wording (built from qll.DEFAULT_RECONCILE_INTERVAL_S, MIN_RECONCILE_INTERVAL_S, ON_APPLIED_TIMEOUT_S) and that the sections exist. The architecture.md test now also asserts the sentence "When it is present it wins and `after` is ignored" after the after_seq entry.
- Mutations (cp backup in /tmp/fix5107, restored with cp, diff empty, git status unchanged): documented default 3600 -> 999 FAILS test_async_questions_md_values_match_code; inverted after_seq semantics FAILS test_architecture_md_documents_the_feed_wire_fields.
- LOW reconcile wording: docs/async-questions.md now says positive below 60 raised to 60; negative or non-numeric refused with config warning, 3600 used.
- LOW diagram: architecture.md line now `?after=&after_seq=&wait=25`; also added "(not when the target is in the sender's own chat)" to the escalation step.
- LOW --apply-relay results: `skipped` and `unknown` added to the other-results list and the exit-2 list (CLI prints also missing/unreachable/etc., already listed).
- Full suite: Ran 3239 tests, OK (skipped=2) (was 3238; +1 new test).

## Pass 2

Fixed the review-2 LOW (tests only, docs unchanged). In tests/test_unit_questions_diagnostics.py, `test_async_questions_md_values_match_code` now collapses whitespace in the reconcile section (`" ".join(recon.split())`) and expects single-space phrases ("(default `3600`", "`3600` is used"). `test_architecture_md_documents_the_feed_wire_fields` flattens the text the same way and matches `**after_seq** .{0,400}? When it is present it wins and `after` is ignored`. Section anchoring is unchanged.

Results (module unit_questions_diagnostics):
1. Re-wrapped the reconcile paragraph and the after_seq sentence with no word changes: 69 tests OK.
2. Mutation, documented reconcile default 3600 -> 999: test_async_questions_md_values_match_code FAILS.
   Mutation, after_seq semantics inverted: test_architecture_md_documents_the_feed_wire_fields FAILS.
3. Restored docs/async-questions.md and architecture.md with cp from /tmp backups. diff against the backups is empty. `git status --short` is unchanged. No git write operations were used.
