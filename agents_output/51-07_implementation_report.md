# Implementation Report - 51-07 Docs and installation

## Summary

Documented the epic 51 surface: the feed contract (wire fields, `after_seq`, rollout matrix, schema v6, `RelayClient.get_answer`) in the top-level `architecture.md`, and the operator behaviour (outcomes, reconcile, `--apply-relay`/`--force`, full option text, escalation, crash trade-off, migration replay, `--status` example) in `docs/async-questions.md`. Epic 23's architecture got a dated note; `docs/questions-contract.md` had a now-wrong statement (button answer = 64-char label) corrected. Two docs-consistency tests added. `install.sh` needs nothing new.

## Files Created

- agents_output/51-07_implementation_report.md — this report

## Files Modified

- architecture.md — new "The answer feed (epics 23, 51)" subsection (endpoint row, `answer_seq`, `after_seq`, per-id `answered_at`/`answer_seq`, `get_answers`/`get_answer`, listener cursors, rollout matrix); `answer_seq` column in the messages table; async-path invariant and index/diagnostics paragraphs updated.
- docs/async-questions.md — escalation subsection; "The answer text", "Outcomes", "The reconcile pass", "Crash safety, and one trade-off", "Migration to the sequence cursor"; `reconcile_interval` in the config sample; `--apply-relay` section; `--status` example (produced by running `format_status` on fake data); troubleshooting step 2b. `on_applied` left as 51-06 wrote it (one canonical section); only a one-line pointer in the config sample.
- docs/questions-contract.md — button-answer rule corrected to the full option text with the fallback (it contradicted 51-05).
- tasks/23_async_questions/architecture.md — dated note (2026-11-26) under 2.4; history not rewritten.
- tests/test_unit_questions_diagnostics.py — `test_async_questions_md_documents_epic51_surface` (flags, keys, every `qll.ENTRY_OUTCOMES` value has a table row) and `test_architecture_md_documents_the_feed_wire_fields`. CLI usage text was already tested by 51-04.

## Verification

- Compile/import: PASS (py_compile of the changed test file; no code modules changed).
- Tests: hooks `python3 tests/run_all_tests.py`: Ran 3238, OK (skipped=2) (+2 new). Relay `./.venv/bin/python -m pytest tests -q`: 370 passed.
- Installed (install.sh --yes re-run): not applicable. Checked: the listener, `claude-questions`, `questions_store.py`, `questions_listen_lib.py` are already in `feature_questions_*`; epic 51 added no new module (changed files: existing hooks, `questions_mcp_lib.py`, relay_server sources reached via `.pth`).

## Item -> canonical doc location

| Item | Canonical location |
|---|---|
| `GET /v1/answers` `after_seq` parameter, `answer_seq` row field, ordering, why | architecture.md, "The answer feed" |
| Per-id endpoint `answered_at` / `answer_seq` | architecture.md, "The answer feed" |
| `RelayClient.get_answers(after_seq)`, `get_answer(message_id)` | architecture.md, "The answer feed" (docstrings in `client.py`) |
| Schema v6 column / trigger / backfill | architecture.md, messages table + "The answer feed" (design: epic 51 architecture §1; relay-server/README.md documents no schema versions, so nothing added there) |
| Rollout matrix | architecture.md, "The answer feed" |
| `seq_watermark` (status, index `seq_watermarks`) | docs/async-questions.md, `--status` section and "How answers travel" |
| `reconcile_interval` | docs/async-questions.md, "The reconcile pass" + config sample |
| reconcile `--status` line and counts | docs/async-questions.md, `--status` section |
| `claude-questions --apply-relay ID`, `--force`, exit codes, `missing`/token_fp recovery | docs/async-questions.md, "`claude-questions --apply-relay ID [--force]`" |
| Outcomes applied/late/acked/cancelled/expired/missing; `already` result | docs/async-questions.md, "Outcomes" |
| `IndexEntry.outcome/closed_at/token_fp` | docs/async-questions.md "Outcomes"; architecture.md "The listener index" |
| Full option text | docs/async-questions.md, "The answer text" (pointer in docs/questions-contract.md) |
| `escalate_after` active time; same-chat escalation dropped | docs/async-questions.md, "Escalation" |
| Crash / pending-retry trade-off | docs/async-questions.md, "Crash safety, and one trade-off" |
| Migration replay from `after_seq=0` | docs/async-questions.md, "Migration to the sequence cursor" |
| `on_applied` + `QUESTIONS_*` env + invariant 8 amendment | docs/async-questions.md, "The `on_applied` hook" (51-06) |

## Decisions

- The task said the top-level `architecture.md` has a `/v1/answers` section; it had only a diagram line, so a section was added under "The relay HTTP API".
- Did not duplicate the on_applied text; the contract doc fix goes beyond the listed scope but the old sentence became false after 51-05.
- Reconcile minimum (values below 60 raised to 60) documented because the code does it; the task text does not mention it.

## Blockers

None.

## Questions for User

None.
