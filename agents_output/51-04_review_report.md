# Review Report - 51-04 Listener: reconcile pass and `claude-questions --apply-relay`

## Verdict: PASS

No issues. No BLOCKER, HIGH, MEDIUM or LOW findings. Two observations are below; neither needs a change.

## Completeness Check

Every bullet in the task's Scope, Tests and Done-when was checked against the code, not the implementer's report.

- **Compile and import:** `py_compile` is clean on `questions_listen_lib.py`, `shell/claude-questions` and `relay_server/client.py`. Both test modules import them.
- **Config:** `reconcile_interval` defaults to 3600 and `0` disables the pass. Values 1-59 are raised to 60. A negative or non-numeric value is a config error and the default is used, so a typo cannot switch the pass off.
- **Scheduling** (`maybe_reconcile`): runs once after the poll loop in `run_cycle`, then once per interval. `<= 0` returns False. The next pass is scheduled before the pass runs. `reconcile()` is wrapped, so nothing reaches the loop.
- **Selection** (`reconcile`): requires a positive id, a `qid`, no `outcome`, no pending record and no sidecar citing the message.
- **Feed choice** (`settle_from_relay`):
  - A `token_fp` picks its feed.
  - No `token_fp` probes each feed. A 404 means next feed. The first non-404 answer gives the feed, and `token_fp` is recorded.
  - Every feed 404ing records `missing`, and the entry then has an outcome, so it is never probed again.
- **States:**
  - `answered` goes through `answer_row` and `process_answer(advance_watermarks=False)`.
  - `cancelled` and `expired` go through `_record_relay_outcome` only. That is an index write, with no queue write and no Telegram edit.
  - `open` and `unknown` change nothing, apart from recording a learned `token_fp` for an open entry in its own locked write.
- **Row builder:** `answer_text` is `label or text`, identical to relay `_format_answer_rows` (`app.py:1322`). `answered_at` falls back to `_now_iso()`. `answer_seq` is carried when present.
- **Watermarks:** the flag is threaded through `_advance_only` and `_terminal`. Outcome, pending and `token_fp` are written as for a feed row.
- **Invariants 4 and 5:** `_mark_entry` never overwrites an outcome or a `token_fp`. `force` skips step 1b only, and ALREADY writes and finalizes nothing.
- **P0-3:** `IndexEntry` and `Index` are untouched. The diff has no dataclass change.
- **`--apply-relay`:**
  - An entry with an outcome returns `unchanged` and prints the outcome. `--force` bypasses that.
  - An unknown id returns `not_found` with exit 2.
  - Output covers the result, the relay state, the outcome and the queue file.
  - `--force` without `--apply-relay` is refused, and `--apply-relay` cannot be combined with other operations.
  - The usage text is updated in the docstring, `--help` and the epilog.
  - The status file is never written. `status_dict` and its write are only in the loop.
- **`--status`:** the `reconcile:` line shows the interval, the last time and the counts. The status file and `--status --json` carry the same block.
- **Module docstring:** the reconcile paragraph sits beside the feed and cursor text. It gives the interval, the selection, "index entries only", and a delay of up to one interval.

## `RelayClient.get_answer` (the `client.py` edit)

- It is purely additive, a 24-line insertion between `get_answers` and `wait_for_answer`. No existing line changed, so existing callers are byte-identical.
- It makes one GET with `params={"wait": 0}`. A 204 returns `{"state": "open"}`.
- Errors go through the shared `_raise_for_error`, so they are `RelayError` with `status_code`. A 404 is distinguishable (`message_not_found` for another installation's id). A transport error raises `RelayError` with no `status_code`, the same as the other methods.
- It returns the full dict including `answered_at` and `answer_seq`. `wait_for_answer`'s `Answer` drops both, so the new method was justified.
- The 4 new tests are real. They use `httpx.MockTransport`, assert method, path, params and call count, and check the 404 status code.
- The relay suite gave 370 passed.

## Verification run

- `unit_questions_listen`: 160 OK. `unit_questions_diagnostics`: 65 OK. Relay suite: 370 passed.
- I did not re-run the full 3200-test suite. The changed modules are covered by the two targeted runs, and the implementer's full run was green.
- Mutations, each on a `cp` backup and restored with `cp`. `cmp` against the backup confirmed the restore, and `git status --short` matches the starting state.

| Mutation | Result |
|---|---|
| Reconcile advances watermarks (`advance_watermarks=True`) | 4 listen + 1 CLI failures, caught |
| `answer_text` uses only `text` | 3 failures, caught |
| Any error marks the feed down (the HTTP-error wrongly skips entries) | 1 failure, caught |
| `answered_at` fallback removed | 1 failure, caught |
| `missing` recorded when only some feeds 404 | 1 failure, caught |
| Schedule set after the pass instead of before | Not caught. This mutant is equivalent: `reconcile()` is wrapped in `try/except`, so before and after behave the same unless it hangs. Not a gap. |

## Judgement calls

- **Sidecar exclusion is sound.** It scans `answered/<qid>.md` for an `answer:<id>` marker for this message id, through the same `_cites_message` that `_sidecar` uses for its own idempotence. The workspace is re-resolved now, so invariant 7 holds. Any failure (unresolvable workspace, unreadable file, no `[questions]`) returns False, which means probe. That is the safe direction. It matches the manager's 51-03 note, and the test is real.
- **An entry whose `token_fp` is not a configured feed is left alone.** This is acceptable. That feed was never asked, so `missing` would be wrong. Reconcile counts it as not probed, and `--apply-relay` reports `unreachable` with the reason.
- **Per-feed "down" logic.** It is keyed only on a missing `status_code`. HTTP errors (500, 502) affect only that entry. A down feed that causes a skip never yields `missing`, because `not_found == len(candidates)` fails. Tests cover both.
- **Invariant 9:** with no `[questions]` there are no index entries to select. Nothing in the selection path requires the section, apart from the sidecar probe, which fails safe.

## Observations (no action)

1. `--apply-relay --force` on an entry whose recorded outcome is `missing`, `cancelled` or `expired`, when the relay now says `answered`, applies the answer. The recorded outcome stays as it was, by invariant 4, so the output reads `applied` beside `outcome: missing`. This is consistent with the rule. 51-07 could mention it when it documents the `--force` recovery.
2. The `load_listen_config` docstring has one over-long line from the edit. This is cosmetic.

## Questions for User

None. The `missing` finality question the implementer raised was ruled on by the manager.
