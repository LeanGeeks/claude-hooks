# Epic 51 — State & orchestration

Read [brd.md](./brd.md) and [architecture.md](./architecture.md) first. [spec_rev2.md](./spec_rev2.md) is the
superseded single-file spec, kept for the record. Where it disagrees with brd/architecture, it is wrong.

## Tasks

| # | Task | Status | Depends on | Notes |
|---|------|--------|------------|-------|
| 51-01 | [Relay: answer sequence and the `after_seq` feed](./51-01-relay-answer-sequence_sonnet.md) | done | — | `relay-server/` only. Schema v6. **Takes effect only when the relay is redeployed (51-08).** |
| 51-02 | [Relay: no escalation into the same chat](./51-02-relay-no-self-escalation_sonnet.md) | done | — | `relay-server/` only. No schema change. |
| 51-03 | [Listener: answer cursor, outcomes, `ALREADY`](./51-03-listener-answer-cursor_opus.md) | done | 51-01 | Index-schema and invariant-2 work. |
| 51-04 | [Listener: reconcile pass and `--apply-relay`](./51-04-listener-reconcile-and-apply-relay_opus.md) | done | 51-03 | |
| 51-05 | [The full option text](./51-05-full-option-text_sonnet.md) | done | 51-03 | Store + listener. |
| 51-06 | [`on_applied` hook](./51-06-on-applied-hook_sonnet.md) | done | 51-03, **P0-5** | Optional; the operator chose P0-5 (b) on 2026-11-25, so it runs. |
| 51-07 | [Docs and installation](./51-07-docs-and-install_sonnet.md) | done | 51-01…51-05 (and 51-06 if run) | |
| 51-08 | [Deploy and live verification](./51-08-deploy-and-live-verification_human.md) | blocked | 51-07 | **human** |

51-01 and 51-02 both edit `relay-server/relay_server/app.py`. Run them one after the other, as the manager prompt
requires anyway.

## Phase 0 — decisions locked before any task agent

- **P0-1 — Allocation by trigger** (D1, architecture §1). No Python call site assigns `answer_seq`. Locked.
- **P0-2 — Wire contract** (D2, D3, architecture §1 and §3): `after_seq` is optional; rows always carry
  `answer_seq`; the listener sends both cursors and detects the relay by the presence of `answer_seq`. Locked.
- **P0-3 — Index entry fields** `outcome`, `closed_at`, `token_fp` (D4, architecture §4), all optional, and
  `Index.seq_watermarks`. 51-03 owns the dataclasses; 51-04 and 51-05 use them and do not reshape them. Locked.
- **P0-4 — `ApplyResult.ALREADY`** (D5). Owned by 51-03; 51-05 builds on it. Locked.
- **P0-5 — `on_applied`: DECIDED 2026-11-25 by the operator: (b)**, the machine-local hook. 51-06 runs as
  specified in its "Scope, if P0-5 is (b)" section, which includes the written amendment of epic 23 invariant 8.
  The original framing follows. Spec rev 2 put a command in `roles.toml`. That
  contradicts epic 23 invariant 8 ("No component spawns anything"), and `roles.toml` reaches the listener
  through git sync, so the command would be code from the remote. Options:
  - (a) drop it and leave the wake to hyppie-flow's own watchdog;
  - (b) a machine-local `[questions_listen] on_applied` in the listener's own config, never read from a
    workspace file, with invariant 8 amended in writing (recommended if it is wanted at all);
  - (c) as rev 2 specified, in `roles.toml`.
  Record the answer here; until then 51-06 stays `optional · blocked`.

## Cross-task invariants

Epic 23's twelve (`tasks/23_async_questions/state.md`) and epic 46's eight bind here. These are added:

1. **Every row that becomes `answered` gets exactly one `answer_seq`**, in the transaction that made it
   answered, and the feed never returns a row with `answer_seq` ≤ the cursor it was asked for.
2. **Rollout in either order** (architecture §3's matrix). Any change that makes one of the four rows behave
   differently from the table is a defect.
3. **Without `after_seq`, `GET /v1/answers` returns the same rows in the same order as before**, plus the
   `answer_seq` key.
4. **An index entry's outcome, once written, is final.** Nothing re-applies or re-finalizes it except
   `--apply-relay --force`.
5. **Watermarks, both of them, advance only in the same locked write as the row's terminal outcome**
   (amends epic 23 invariant 2 to cover the seq watermark). Reconcile moves neither.

## Notes for the orchestrator

- **Shared checkout.** Other work may be in flight in this repository. Agents never run repo-wide git
  operations (`stash`, `checkout .`, `reset`, `clean`). Commits are by pathspec, for this epic's files only.
- **`agents_output/` is git-ignored but tracked.** Reports are committed with `git add -f`; tell the committer.
- **Suites run in the foreground.** Tell agents not to poll for a running suite with `pgrep -f run_all_tests`
  (it matches itself and never exits).
  - Hooks: `python3 tests/run_all_tests.py`.
  - Relay: `cd relay-server && ./.venv/bin/python -m pytest tests -q` (see `relay-server/README.md`).
  - Record both baselines in the log before 51-01.
- **Do not let one agent run a suite while another is mid-edit** in files that suite imports (epic 46's log,
  2026-11-15).
- **Reviewer mutation testing** uses a `cp` backup of the file and restores it from that backup, never with
  `git checkout`, then confirms with `git status` that the tree is as it was.
- **Nothing in this epic touches the live relay, the live index or a real workspace** before 51-08. Tests use
  the relay's `app_client` fixtures and the listener's fake client.

## Log

- **2026-11-25 — epic cut from spec rev 2** after a handover review checked it against the code and the live
  relay database (brd §8). Not started.
- **2026-11-25 — suite baselines before 51-01.** Relay: `345 passed` (13.6 s). Hooks: `Ran 3100 tests … OK
  (skipped=2)` (561 s). The relay `.venv` was broken (system Python is now 3.14.4 and `.venv/lib` was gone);
  it was rebuilt per `relay-server/README.md` (`python3 -m venv --clear .venv`, fastapi 0.165.0, pydantic
  2.14.4, pytest 9.2.0) before the relay baseline was taken.
- **2026-11-25 — 51-01 done.** Schema v6 (`answer_seq`, trigger allocation, O(n) backfill), `after_seq` feed,
  `AnswerResponse.answered_at`/`answer_seq`, `RelayClient.get_answers(after_seq=None)`. Relay suite 363 passed
  (+18); hooks suite 3100 OK (client.py touched). One review fix: backfill tie-break test. Not deployed (51-08).
  Reports: `agents_output/51-01_*`. Committed `8271da2` (with the epic folder and the stub).
- **2026-11-25 — 51-02 done.** Same-chat escalation dropped at send (stored as no escalation, info log) and
  cleared without sending in reaper pass 4. Relay suite 366 passed (+3). `tests/test_cancel_cascade.py`'s two
  self-escalating fixtures now escalate to a second chat; the reviewer confirmed the assertions keep their
  meaning. Review: no issues. Not deployed (51-08). Committed `0f67c62` (message amended from `6702c1f` to fix
  the trailer; same tree).
- **2026-11-25 — 51-03 ruling (manager, under P0-4/D5; operator may override).** A crash after the queue write
  and before the first finalize now replays as `ALREADY`, with no Telegram finalize. Such a replay cannot be told
  apart from a migration replay: both have no outcome and an existing answer block. The answer is applied;
  only the ✅ edit is missed, and the relay's `render_dirty` sweep still clears `#unanswered`. Two crash-replay
  tests now assert `finalized=False`. **For 51-04:** an answer that ends in the sidecar records no outcome
  (there is no `sidecar` outcome), so reconcile would re-probe it hourly. 51-04 should exclude such entries.
  The same trade-off also covers a `pending` retry whose earlier attempt failed *after* the store write: the
  retry returns `ALREADY` and does not finalize (51-03 review).
- **2026-11-25 — 51-03 done.** Both cursors sent; mode detected per page; both watermarks advance only in the
  row's terminal write. `IndexEntry.outcome`/`closed_at`/`token_fp` and `Index.seq_watermarks` per architecture
  §4. `ApplyResult.ALREADY`; `process_answer` gains the return value `"already"`. The MCP writes `token_fp` for
  `ask` and `notify`. The fake relay client now keeps an answer log and has an `old_relay` switch. 8 existing
  assertions were changed as required by D5/P0-4 (the reviewer checked each). One review fix: tests pin
  invariant 4 (outcome and `token_fp` never overwritten). Hooks suite 3160 OK (skipped=2). Not installed.
  Committed `352c9b6`.
- **2026-11-25 — P0-5 decided by the operator: (b)**, the machine-local `[questions_listen] on_applied` hook.
  51-06 moves from `optional · blocked` to `todo`.
- **2026-11-25 — 51-04 ruling (manager).** `missing` stays final, as architecture §6 specifies. One edge case
  follows: an old entry with no `token_fp`, whose token is removed from `config.toml` and later re-added, is
  recorded `missing`, and its later feed answer is skipped by step 1b. `--apply-relay ID --force` recovers it;
  51-07 documents this. 51-04 also added a public `RelayClient.get_answer(message_id)` (one `wait=0` call).
  It is additive and live on this machine through the checkout `.pth`.
- **2026-11-25 — 51-04 done.** Reconcile runs once after the first poll, then every `reconcile_interval`
  (3600 s by default; `0` disables it). It moves no watermark. It skips entries whose sidecar already cites
  the message id. A transport error marks the feed down for the rest of that pass. `claude-questions
  --apply-relay ID [--force]` and the reconcile line in `--status` are in. Hooks suite 3200 OK (skipped=2),
  relay suite 370. Review: no issues; 5 of 6 mutations caught, and the sixth is an equivalent mutant.
  **For 51-07:** `--force` on an entry recorded `missing`, `cancelled` or `expired` can apply an answer while the
  recorded outcome stays as it was (invariant 4). Document that alongside the recovery. Committed `113db70`
  (message amended from `407aac4` to fix the trailer; same tree).
- **2026-11-25 — 51-05 done.** The store helper `resolve_answer_text` turns a button label into the full option
  text. It uses the entry's last `**Options:**` list, and only when the label number equals `option_idx+1` and
  the option starts with the label text. Otherwise the label is written. The listener's `_write` holds the store
  lock across resolve and apply. `PendingApply.option_idx` is optional. Text replies are byte-identical.
  Review fixes: tests for the prefix guard, the last-header rule and hostile-text resolution, plus the
  single-lock change. Hooks suite 3219 OK (skipped=2). Committed `9c786f7`.
- **2026-11-26 — 51-06 done (P0-5 b).** `[questions_listen] on_applied` is an argv list read only from the
  listener's own config; a string or malformed value is rejected. It fires once per `applied`/`late` apply (feed,
  pending retry, reconcile, `--apply-relay`), never for `already`/`acked`/`pending`/reconcile-recorded outcomes,
  after the terminal write and outside every lock. It is detached, with event data in `QUESTIONS_*` env, and a
  daemon reaper kills its process group at 10 s. The first review FAILED (HIGH): the `--apply-relay` CLI exited
  before the reaper and orphaned a hung hook. The fix is a bounded `wait_for_hooks` before the CLI exits.
  Guard tests were also added for the Q-613 shape. Epic 23 invariant 8 is amended in
  `tasks/23_async_questions/state.md` and `docs/async-questions.md`. Hooks suite 3236 OK (skipped=2); −11
  de-duplicated config tests, +3 new ones. Committed `e57dc1a`.
- **2026-11-26 — 51-07 done.** The feed contract (`after_seq`, `answer_seq`, the rollout matrix) is in a new
  "The answer feed" section of the top-level `architecture.md`, which had none, with a dated pointer from epic
  23's architecture. `docs/async-questions.md` covers reconcile, `--apply-relay`/`--force` recovery and its
  edge cases, outcomes, the full option text, active-time escalation and the same-chat drop, `on_applied`,
  the D6 replay and the `--status` example. `docs/questions-contract.md` no longer says a button answer is
  the 64-char label. `install.sh` needs nothing new and was not run. Docs-consistency tests tie the documented
  values to code constants and are whitespace-insensitive. Two review rounds: values-not-terms (MEDIUM), three
  wording fixes, and wrap-brittleness (LOW, test-only, accepted on the fixer's re-wrap and mutation proof).
  Hooks suite 3239 OK (skipped=2), relay suite 370. Committed `8ee18b0`.
- **2026-11-26 — engineering done; 51-08 awaits the operator** (blocked on human evidence). Nothing was
  deployed or installed, and nothing touched the live relay, an index or a workspace. 51-08 needs to know three
  things. (1) `RelayClient.get_answer` (51-04) is already importable on this workstation through the checkout
  `.pth`; nothing calls it until the hooks are reinstalled. (2) The relay deploy ships the whole
  `relay-server/` tree, so check what else is undeployed (51-08 "Before deploying"). (3) The rulings to confirm
  or override are the crash/pending-retry ✅-edit trade-off (51-03) and `missing` finality (51-04).
