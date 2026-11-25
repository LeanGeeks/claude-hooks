# Implementation Report - 51-04 Listener: the reconcile pass and `claude-questions --apply-relay`

## Summary

The listener now runs a reconcile pass: once after the first poll, then every `[questions_listen] reconcile_interval` seconds (default 3600, `0` disables it). For each index entry with a `qid`, no `outcome`, no `pending` record and no sidecar citing it, the pass makes one `wait=0` call to the per-id endpoint on the entry's feed. It picks that feed by `token_fp`, or for an entry with no `token_fp` it probes each feed (404 means try the next; every feed 404ing records `missing`). By state:
- `answered`: a feed-shaped row goes through `process_answer` with `advance_watermarks=False`.
- `cancelled` / `expired`: recorded, with no queue write and no edit.
- `open` and errors: nothing.

The pass moves no watermark and never raises into the loop.

`claude-questions --apply-relay ID [--force]` runs the same steps for one id, and `--status` shows the last pass and its counts.

## Files Created

- none (apart from this report)

## Files Modified

- `.claude/hooks/questions_listen_lib.py`
  - Config:
    - `ListenConfig.reconcile_interval`, parsed from `[questions_listen] reconcile_interval`.
    - `0` disables the pass. Values 1–59 are raised to 60 (`MIN_RECONCILE_INTERVAL_S`). A negative value or a non-number is a config error and the default is used, so a typo cannot switch the safety net off.
    - The interval is shown in `redacted()`.
  - `process_answer(..., *, advance_watermarks=True, force=False)`:
    - `advance_watermarks=False` is threaded through `_advance_only` and `_terminal`. The outcome, the pending record and `token_fp` are written exactly as for a feed row; the cursors are not.
    - `force` skips step 1b. It is used only by `--apply-relay --force`.
  - New `Listener` methods:
    - `maybe_reconcile` is called in `run_cycle` after the poll loop and before `retry_sync_pending`.
    - `reconcile`.
    - `settle_from_relay`, which implements §6 steps 1–3.
    - `answer_row`, the shared row builder: `label` or `text`; `answered_at` falls back to `_now_iso()`; `answer_seq` is carried when present.
    - `_record_relay_outcome`, which goes through `_mark_entry` and so never overwrites.
    - `apply_relay` and `_queue_file`.
    - `_sidecar_on_record`.
  - `_sidecar`'s marker scan is factored into `_cites_message` and `_sidecar_path`, which reconcile reuses.
  - Status:
    - The status file gains `reconcile: {interval, last: {at, probed, applied, recorded, missing}}`.
    - `format_status` prints a `reconcile:` line (`_format_reconcile`).
  - Docs:
    - The module docstring has a reconcile paragraph next to the feed/cursor text. It gives the interval, the selection, and the limits: index entries only, never rows the index never knew; up to one interval of delay.
    - The runtime invariants block and the public API list are updated.
- `relay-server/relay_server/client.py`
  - New `RelayClient.get_answer(message_id) -> dict`: one `GET /v1/messages/{id}/answer?wait=0`. A 204 returns `{"state": "open"}`; errors raise `RelayError` with `status_code`. It is additive. See Decisions for why it was needed.
- `relay-server/tests/test_relay_client.py`: 4 tests for `get_answer`.
- `shell/claude-questions`
  - `--apply-relay ID [--force]` (`cmd_apply_relay`). It prints the result, the relay state, the recorded outcome with `closed_at`, and the queue file. `--json` is supported.
  - Exit codes:
    - 0 for `applied`, `already`, `acked`, `cancelled`, `expired`, `open` and `unchanged`.
    - 2 for `not_found` (no index entry), `pending`, `missing`, `unreachable` and `unknown`.
    - 1 when no relay is configured.
  - `--force` without `--apply-relay` is refused, and `--apply-relay` cannot be combined with the other operations or the diagnostic flags.
  - The usage text is updated in the module docstring, `--help` and the epilog. `--status --json` gains `reconcile`.
- `tests/test_unit_questions_listen.py`
  - `FakeRelayClient` gains `get_answer`:
    - `states[id]` holds a response or an exception.
    - Otherwise a `foreign` id gets a 404, an id in the answer log is `answered`, and any other id is `open`.
    - `feed_blind` makes the feed return nothing while the per-id endpoint still answers.
  - New classes: `TestReconcile`, `TestReconcileFeedProbing`, `TestReconcileSchedule`, `TestAnswerRowBuilder`, `TestApplyRelayMethod`, `TestReconcileStatus` (28 tests).
- `tests/test_unit_questions_diagnostics.py`: `TestApplyRelay`, 12 tests driven through `main(argv)`. This is where `shell/claude-questions` is tested.

## Verification

- Compile/import: PASS. `python3 -m py_compile` ran on all six changed files. Both test modules import the changed lib and CLI.
- Tests, per module (`python3 tests/run_all_tests.py --module <m>`):
  - `unit_questions_listen`: 132 → 160 OK.
  - `unit_questions_diagnostics`: 53 → 65 OK.
- Relay suite: `cd relay-server && ./.venv/bin/python -m pytest tests -q` gave `370 passed` (baseline 366, plus 4).
- Full hooks suite: `python3 tests/run_all_tests.py > /tmp/51-04-suite.log 2>&1` gave `Ran 3200 tests in 525.715s`, `OK (skipped=2)`, exit 0. The baseline was 3160; the 40 new tests are 28 in listen and 12 in the CLI.
  - The first full run piped into `tail`, and that lost the summary line, so I re-ran once with the output going to a file.
  - The harness moved both runs to the background after 180 s. I waited on the output file and never ran `pgrep`.
- Mutation checks. Each mutation was made on a `cp` backup and restored from it; afterwards the sha256 was identical and `git status` showed only this task's files plus the pre-existing `state.md` change. Every mutation was caught:
  1. Reconcile advances the watermarks: listen 4 failures, CLI 1.
  2. The sidecar exclusion removed: 1.
  3. The pending exclusion removed: 5.
  4. The interval always due: 2.
  5. `apply_relay` ignores an existing outcome: listen 1, CLI 1.
  6. `force` ignored in step 1b: listen 1, CLI 1.
  7. A 404 not treated as "next feed": 1.
- Installed (install.sh --yes re-run): no. The brief forbids it.

## Decisions

- **Sidecar entries are excluded by the sidecar file itself.**
  - Selection skips an entry when `answered/<qid>.md` in its re-resolved workspace has a `<!-- answer:N -->` marker for its message id. This is the same scan `_sidecar` uses for its own idempotence, now factored into `_cites_message`.
  - There is no new outcome value and no dataclass change. The sidecar file is the durable record, and the index alone cannot distinguish a sidecared answer from one never seen.
  - Any doubt (the workspace does not resolve, the file cannot be read) means "probe". The cost is one `resolve_target` and one file read per open entry per pass. `--apply-relay` does not apply this exclusion: the operator asked explicitly.
- **Why `client.py` changed although the brief expected not.**
  - `RelayClient` had no single `wait=0` call. `wait_for_answer` is the loop that §6 rules out, it waits at least 1 s per call, and its `Answer` drops `answered_at`/`answer_seq`, which the row builder needs.
  - Calling `client._request` from the listener would have coupled the hooks to a private API. So I added the public `get_answer`, which is additive, and ran the relay suite.
  - Note: the `.pth` installed by `install.sh` points at the checkout, so this client is live for anything that imports `relay_server` on this machine. A new method changes no existing call.
- **An outage costs one timeout per feed per pass.** A transport error (a `RelayError` with no `status_code`) marks that feed down for the rest of the pass, so N open entries do not each pay `RelayClient`'s retry backoff. An HTTP error (500, 502) affects only that entry. Neither records anything, and the next pass asks again.
- **Counts:**
  - `probed`: entries for which at least one call was made.
  - `applied`: `process_answer` returned `applied`, which includes late answers.
  - `recorded`: `cancelled`, `expired` and `already` (an answer the queue file already held, now recorded as `applied` with no edit).
  - `missing`.
- **Feed probing records `token_fp`** for an `open` entry too, in its own locked write, so the next pass asks only that feed. For `answered`, `_terminal` records it in the outcome write; for `cancelled`/`expired`, in the same write as the outcome.
- **An entry whose `token_fp` is not a configured feed** is left alone: no call, no `missing`, because that feed was never asked.
- **`--apply-relay` and ALREADY.** `--force` bypasses step 1b. On an answer already in the file, the store returns `ALREADY`: nothing is written, nothing is finalized, and the CLI prints `already — the queue file holds this answer; nothing written`. The recorded outcome and `closed_at` stay as they were (invariant 4). If the answer block was removed by hand, `--force` re-applies it (tested). `--force` on an ack re-finalizes it, which invariant 4 allows only through this flag.
- **`--apply-relay` never writes the status file.** That file belongs to the resident listener.
- The schedule is set before the pass runs, so a pass that raises is not retried every cycle.
- The listener test base keeps the default interval of 3600, so every existing test now also runs a first-cycle reconcile against the fake (default `open`). The whole module stayed green with it.

## Blockers

None.

## Questions for User

1. **`missing` is final, and that can lose a late answer.** This is spec behaviour; I am flagging it, not changing it. A legacy entry with no `token_fp` whose installation token was removed from `config.toml` 404s on every configured feed and is recorded `missing`. If that token is added back and its feed later delivers the answer, step 1b skips the row. Entries the MCP wrote since 51-03 carry `token_fp` and are left alone in that case. `--apply-relay ID --force` recovers such an entry. Is that acceptable, or should `missing` be recorded only when the entry has a `token_fp`?
