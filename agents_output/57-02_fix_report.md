# Fix Report - 57-02

## Fixes Applied
- Review LOW #2 (exact-line pins) in `tests/test_unit_questions_listen.py`, class
  `TestEscalatedAnswerProvenance`:
  - Added a one-line helper `answer_line()` that extracts the queue's single
    `**Answered by:**` line whole — same extraction style as the existing
    `next(l for l in self.queue_text().split("\n") if l.startswith(...))` pattern
    used by nearby tests.
  - Converted the four marked-line pins from full-line `assertIn` to exact-line
    `assertEqual` via that helper, at the reviewer's cited spots
    (`test_marked_event_writes_the_suffixed_line`,
    `test_per_id_settle_applies_the_suffixed_line`,
    `test_pending_record_carries_the_marker_through_a_retry`,
    `test_title_falls_back_to_operator_without_a_resolvable_default` — was
    lines 495-498, 545-547, 569-571, 605-608). Each pin now asserts the full
    rendered line, e.g. `**Answered by:** @hpl (answered by Product lead) ·
    2026-08-27T09:00:00Z · relay #4187`, so extra text after `relay #4187` on
    the line would now fail the test.
  - Unchanged, as instructed: the two unmarked tests keep their `assertIn` pins,
    and all whole-file negative assertions (`assertNotIn("(answered by", …)`,
    `assertNotIn("answered by", finalize)`) stay as they are.
- Only `tests/test_unit_questions_listen.py` was touched;
  `questions_listen_lib.py` is untouched by this fix.

## Accepted (not fixed)
- LOW #1 — the unconditional `existing.escalated = escalated` overwrite on
  pending refresh (`questions_listen_lib.py:~1943`): mirrors the adjacent
  `existing.option_idx` last-write-wins pattern, reachable only via a
  pathological relay downgrade mid-flight; recorded as accepted by the
  orchestrator.

## Verification
- Compile: PASS (`python3 -m py_compile tests/test_unit_questions_listen.py`)
- Module suite: `python3 tests/run_all_tests.py --module unit_questions_listen`
  — **Ran 195 tests … OK**, exit 0.

## Blockers
None.
