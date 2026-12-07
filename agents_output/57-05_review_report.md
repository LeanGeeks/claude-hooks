# Review Report - 57-05 Clients stop authoring terminal text

## Verdict: PASS

No blocker, no high. Every task requirement is met, all deletions verified orphan-free,
both suites green with the claimed counts, and the D6 done-when holds at grep level. Two
LOW cosmetic findings (stale docstring fragments) and one accepted-observation note for
the 57-07 release notes.

## Completeness Check

| Task requirement | Verdict | Evidence |
|---|---|---|
| Listener: `_finalize`'s `edit_message` PATCH and `_finalize_text` deleted | **Met** | Both methods gone from `.claude/hooks/questions_listen_lib.py`; `grep -rn "_finalize\|_finalize_text\|FINALIZE_TEXT_BUDGET"` over all client dirs returns nothing; `import html` removed (no `html.` refs remain). |
| Watermarks, `_record_applied`, queue application stay | **Met** | `questions_listen_lib.py:1449-1451` (step 5 `_record_applied` under `error is None and not already`), `:1455-1463` (`_terminal` writes outcome `applied`/`late` + watermarks), ack branch `:1429-1436` still writes `outcome="acked"` via `_advance_only`; `retry_pending` `:1955-1960` unchanged in structure. |
| Late-answer **queue** recording stays; chat note dropped (P0-6) | **Met** | `_apply` returns `(error, late, already)` with LATE still mapped to a success (`:1650-1655`); `process_answer` sets `outcome="late"` (`:1455`); `retry_pending` `_drop_pending(..., outcome="late" if late else "applied")` (`:1958`). P0-6 documented in the `_apply` docstring (`:1593-1596`). Test `test_answer_after_withdrawal_is_recorded_in_the_queue_with_no_chat_edit` asserts `outcome == "late"` and `client.edits == []`. |
| `_apply`'s `written` tuple element and its `resolve_answer_text` call removed | **Met** | Signature is 3-tuple at all four call/stream sites (`process_answer`, `retry_pending`, two test helpers). `resolve_answer_text` itself stays in the store with its own tests (`tests/test_unit_questions_store.py:2560-2620`, ~10 assertions) and its docstring now records the retired consumer. |
| Router: `finalize_message` no longer composes/edits/strips for answered relay messages; dead path removed | **Met** | `finalize_message` and `edit_message_text` both deleted from `.claude/hooks/telegram_permission_router.py` (diff removes 46 lines; nothing re-adds them). Runtime pin: `assertFalse(hasattr(tpr, "finalize_message"/"edit_message_text"))` twice in `tests/test_integration_permission_request.py:2272-2273, 2343-2344`. |
| Non-relay legacy use of `edit_message_text`: verdict recorded | **Met** | Verified independently: its only production caller was `finalize_message`, and every `finalize_message` caller targeted relay messages — no legacy use exists. Report states this under Decisions. |
| Three finalize callers close with `remove_inline_buttons` only | **Met** | `permission_request_hook.py:460` (`_finalize_agent_decision` → `remove_inline_buttons(message_id)`), `:830` (`_finalize_on_terminal_win`, per-record cancel, token-aware), `:884` (`_finalize_losing_groups`, cancel + REPLY state write with `reply_text=text` intact). The `terminal_answers` scan and `parse_terminal_answers` are gone; `rows` is still consumed by the sibling sweep (`:843-856`), so no dead reads. |
| `parse_terminal_answers`, `TERMINAL_ANSWER_*`, `_ChildRecord.body`, `render_permission_body` import, `import re` deleted | **Met** | All gone; repo-wide grep finds no code reference (only historical task docs and the new absence-pinning tests). `render_permission_body` survives where it is genuinely used: `telegram_permission_router.py:754` (inside `send_permission_message`) and tests. `re` has no remaining use in the hook. `send_question_message` renders internally (`telegram_permission_router.py:921`), so the discarded `_body` call was redundant and D8 output is unchanged. |
| MCP: `provenance` populated at ask, nothing for acks | **Met** | `questions-mcp/questions_mcp_lib.py:660` builds `f"{qid} · {ws_id}"` after the queue write (`qid = new_entry.qid` at `:625`; write-before-send at `:598-615`); passed on both send attempts (`:680`, `:698`); `notify` never passes it and `_send_notification` only includes the key when set (`:347-348`). |
| Tests: listener no-edit + records, router no compose/edit, double-✅ regression, MCP provenance | **Met** | See Focal F — all four bullets present and meaningful. |
| Old-relay note for 57-07 (invariant 4) | **Met** | Report §"Old-relay view" is accurate — I verified the subtle claim: `notify(ack=True)` sends `kind="question"` with a keyboard (`questions_mcp_lib.py:925`), so `awaits_human` is True and the old relay's sweep really does drop the tag/keyboard on ack; questions likewise via `render_dirty`. |
| 57-04 handover: reaper sweep docstring | **Met** | `relay-server/relay_server/reaper.py:729-741` — comment-only diff, "hook's PATCH lands within a second" replaced by the eager-webhook story with the 57-05 date. |
| Constraint: grouped/blocking delivery machinery unchanged (D8) | **Met** | `_try_send_group` sends byte-identically (send renders internally); wait loops, state-store writes, `resolve_via_terminal` sweep, role-token routing all untouched; only finalize authorship changed. |
| Done when: D6 grep-verifiable; double-marker regression exists and passes | **Met** | See Focal G. |

## Focal findings

**A. Blocking-flow bake removal — verdict: correct, spec-ordered, no forever-stale state.**
The three callers now keyboard-strip only, exactly per brd D6 and architecture §6. Per
path, on the NEW relay, what renders the final chat state:

- **Answered relay messages** (async asks, permission/question taps, acked
  notifications): the 57-04 eager webhook edit renders body + one marker and drops the
  keyboard; on edit failure `render_dirty` stays set and the sweep retries
  (`app.py:1588-1660`). The listener's retired PATCH was always a second author here.
  The client-side tap strip in `wait_for_response` (`permission_request_hook.py:538`)
  now runs *after* the webhook's edit; I traced the relay's cancel endpoint
  (`app.py:1014-1031`): it flips only `state='open'` rows, so a cancel of an
  already-answered row reports `already_closed` and never overwrites the answered
  render — the double-marker race is structurally closed, not just tested.
- **Agent decisions** (no tap, relay never learns): cancel flips open→cancelled and the
  endpoint itself re-renders the canonical body untagged with `keyboard=None`
  (`app.py:1037-1051`). The chat keeps the true prompt body, keyboard gone, nudges
  gone — **with no marker, forever, by design**: no `answer_json` exists relay-side, so
  the relay's renderer could not compose one, and D6 forbids the client from doing it.
  This is the spec's explicit order (D6 "the blocking router no longer composes or
  PATCHes finalize text"), not a defect. Worth one line in the 57-07 release notes.
- **Losing groups**: same cancel re-render per message; the winning group is finalized
  relay-side (grouped finalize, unchanged per D8). No marker on the loser by design;
  the losing rows still carry `reply_text` for the agent via the state store
  (`permission_request_hook.py:891-897`).
- **Cancels**: endpoint unchanged (D8); `revoke_telegram_message` untouched.

Residual nuance (pre-existing, committed in 57-04/earlier, not a 57-05 regression): the
cancel flip clears `render_dirty` in the same UPDATE and the re-render is best-effort,
so a failed cancel edit can leave a `#unanswered` tag on a cancelled row with no sweep
retry. Before 57-05 the client PATCH was a second tag-dropping chance; that chance is
gone by order of D6. The keyboard still always comes down (`edit_reply_markup` runs
unconditionally). Accepted; noted for completeness. Similarly, an ack-notification whose
eager edit fails keeps a dead keyboard (notifications never set `render_dirty`) — a
57-04 design point already accepted in its review, outside this diff.

**B. Deletion completeness and safety — verdict: clean.** Every deleted name was greped
repo-wide (code, tests, installer-shipped docs, `.claude/bin/`, install.sh): zero code
references remain. Specifics: `import html` (listener) and `import re` (hook) have no
remaining uses; `render_permission_body`/`render_question_body` stay in the router where
the send paths use them; `TERMINAL_ANSWER_PLACEHOLDERS` had no consumer outside the
deleted parser (the reducer stores the raw maps verbatim — that is now the record);
`_ChildRecord.body`'s only reader was the bake. `resolve_answer_text` genuinely retains
purpose as the documented resolution-rule mirror of `apply_answer` with ~10 store tests.
The relay client's `edit_message` (PATCH-of-record surface) keeps exactly one caller:
the withdraw path (P0-7 out of scope).

**C. What must survive, survives — verdict: all present.** Watermark discipline
(asserted across the reworked crash tests: `kill -9` at index lookup, resolve, apply,
watermark-advance all replay exactly once); `_record_applied` asserted via
`listener.last_applied["qid"]`/`["message_id"]`; `outcome="late"` in both `process_answer`
and `retry_pending`; losing-row `reply_text` state-store records intact; the whole
state-store/`_mark_relay_resolved` surface untouched; `remove_inline_buttons`/
`revoke_telegram_message`/`delete_message` unchanged; the grouped delivery machinery
(send loop, wait phase, sibling sweep) untouched except authorship; the
`wait_for_response` Telegram-tap strip (old-relay degradation guarantee) stays at
`permission_request_hook.py:538`.

**D. `relay_server/client.py` touch — verdict: correct and minimal.** 5 lines + 1 kwarg,
mirroring the `nudge_schedule`/`escalate_to_token` optional-field pattern exactly; all
three `send_message` call sites (MCP ×2, router ×1) are keyword-style, so the additive
default breaks nothing. `git status` confirms `client.py` + `reaper.py` are the only
relay-server changes, and the reaper diff is docstring-only. Old-server compat: no
`model_config`/`extra` anywhere in `models.py` (current or pre-epic `14f7197`), so
pydantic's default `extra="ignore"` swallows the unknown key on an old server; the
current server has had `CreateMessageRequest.provenance` since 57-03 (`models.py:69`),
threaded into `payload_json` via `body.model_dump_json()` (`app.py:648`) and read back
by the renderer (`render.py:222-225`). Justified: the MCP cannot populate the payload
field without the client carrying it.

**E. MCP provenance — verdict: correct.** `qid` is `new_entry.qid` from the store's
create (allocated client-side before send; non-None after a successful write — an
explicit `id` flows through opaque and harmlessly). `ws_id = store.workspace_id`
(`:579`). Shape matches D2 (`Q-677 · hyppie-flow`); tests pin `startswith("Q-")`,
the ` · ` separator, single line, no markup. Both send attempts carry it (primary and
no-ladder retry — pinned by `test_ladder_rejection_retry_keeps_the_provenance`);
`notify` in both modes sends no `provenance` key (pinned by two tests); the ack
(`qid=None`) case sends nothing.

**F. Test deltas (−19 net) — verdict: every removal pins deleted behavior only.**
Enumerated: listener −3 true removals (`test_crash_between_apply_and_patch_replays_exactly_once`,
`test_transport_error_on_patch_is_survivable`, `test_failed_patch_still_advances_the_watermark`
— all PATCH-path; their surviving properties — marker applied, watermark advance — are
asserted by the reworked no-edit tests), 8 renames, +1 new. Integration −6 true removals
(4 × TestFinalizeMessage on the deleted helper; `test_edit_message_text_routes_by_token`;
`test_notes_only_answer_reaches_the_chat_as_the_note` — the chat bake; notes-on-row
still covered by TestReduceToolResponse fixture case 3), 9 renames, +4 new.
`test_unit_terminal_answers.py` −20 (all three parse-tier classes + the round-trip
test's parse assertion; the reducer and row round-trip tests kept). `+5` MCP provenance
tests. Net −19, matching 3636 → 3617. The new tests do what the task asks: the no-edit
assertions (`client.edits == []` / `fake.mock_calls == ["cancel_message", ...]`) fail if
any edit creeps back — the fake keeps `edit_message` precisely as a tripwire
(`test_unit_questions_listen.py:231-234`); watermarks and `_record_applied` advancement
are still asserted; the late answer is queue-only with no chat interaction. The
double-✅ regression runs under BOTH relay variants via the pre-existing subclass
mechanism (`TestApplyPipelineOldRelay(TestApplyPipeline)`, `OLD_RELAY = True`, fakes a
pre-v6 relay that ignores `after_seq` — faithful for what it models; the pinned
invariant, "no client edit", is variant-independent). The grouped-flow variant drives
the *real* `remove_inline_buttons` against a MagicMock client and pins the exact call
list `["cancel_message", "cancel_message"]` with `edit_message` never called — a
mechanism-level simulation (the "webhook-rendered text" is represented by the row
state, and since these clients have no other chat-mutation surface — cancel carries no
`final_text` from any caller — zero edit calls is exactly "one marker survives"). Sound.
Router cancels-not-PATCHes are additionally asserted through the real
`remove_inline_buttons` in `test_no_roles_configured_still_strips_the_keyboard`.

**G. Grep proof — verdict: holds.** Re-ran both implementer greps verbatim:
`finalize_message|edit_message_text|_finalize_text|FINALIZE_TEXT_BUDGET` over
`.claude/hooks questions-mcp relay-server/relay_server .claude/bin` → zero matches
(`relay_server/app.py`'s `_idem_finalize` is an unrelated relay-side idempotency
helper). `\.edit_message(` → exactly one hit, `questions_ops.py:177`, the withdraw
path's `_send_text` (P0-7 out of scope, replaces text of an already-closed message —
an operator action, not a terminal answer edit). A marker scan of client code finds no
terminal-text composition: the remaining `🤖` strings are creation-time body text, and
`set_message_reaction` is a documented no-op shim. The listener, router and permission
hook issue no Telegram text edit anywhere.

## Issues Found

### Issue 1: [LOW]
- **File:** tests/test_unit_questions_listen.py:120
- **Problem:** `FakeRelayClient`'s docstring still opens "Stands in for `RelayClient` —
  the feed and the finalizing PATCH"; the finalizing PATCH no longer exists (the fake's
  `edit_message` is now a tripwire for the no-edit assertions, as its own method
  docstring correctly says).
- **Fix:** Reword to "the feed and the PATCH tripwire" or similar. Cosmetic; no
  behavior.

### Issue 2: [LOW]
- **File:** relay-server/tests/test_messages.py:239
- **Problem:** Comment still describes "``finalize_message`` in the hook PATCHes the
  baked answer text and *then* cancels" as the caller pattern behind the cancel
  endpoint's `already_closed` semantics. No client performs that pattern after 57-05.
  Pre-existing file, untouched by this diff; the tolerance the comment documents
  remains valid endpoint behavior, so this is historical rather than wrong.
- **Fix:** Optional: reword to past tense or note the pattern's retirement (57-05).
  Could ride along with any future relay-test touch; not worth a dedicated change.

(Also noted, not charged to this diff: `RESOLUTION_SOURCE_TERMINAL` is imported-unused
in `permission_request_hook.py:82` — present identically at HEAD.)

## Code Quality Notes

- The deletion discipline is exemplary: dead code removed rather than stubbed, absence
  pinned at runtime (`assertFalse(hasattr(...))` ×2), and the test fake deliberately
  keeps `edit_message` as a counted tripwire so a reintroduction fails loudly.
- `_apply`'s signature shrink (4-tuple → 3-tuple) is propagated to every call site
  including the test helpers that simulated crashes — no stale unpacking anywhere.
- The new grouped double-✅ test builds its scenario through the real router client
  registry (`_router_state`) rather than patching `remove_inline_buttons` itself — the
  right altitude: it would catch a future router-side edit call, not just a caller-side
  one.
- Docstring hygiene across the retired surfaces is thorough (store `ALREADY` docstring,
  `notify` docstring, listener module docstring, posttool `reduce_tool_response`), and
  the store/posttool files are verified comment-only.
- Observation for 57-07 release notes (by design, D6): after this lands, an
  agent-decided prompt and a losing group's messages show the intact question body with
  the keyboard stripped and **no marker** on the new relay, permanently — "silent chat"
  now means "decided elsewhere", and the state store is the record. The implementer's
  report covers the old-relay view precisely but leaves this new-relay consequence
  implicit.

## Test Run

- Byte-compile: `python3 -m py_compile` over all 8 changed modules + 7 changed test
  files — PASS. Plain imports of `questions_listen_lib`, `telegram_permission_router`,
  `permission_request_hook`, `questions_store`, `posttool_hook`, `questions_mcp_lib`
  (system python) and `relay_server.client`/`relay_server.reaper` (relay venv) — PASS.
- Hooks suite: `python3 tests/run_all_tests.py` → **Ran 3617 tests in 276.923s —
  OK (skipped=4)**. Matches the implementer's 3617 OK / 4 pre-existing skips; delta vs
  HEAD's 3636 is exactly −19, reconciled per-file (listener −2 net, integration −2 net,
  terminal_answers −20, questions_mcp +5).
- Relay suite: `cd relay-server && ./.venv/bin/python -m pytest tests -q` → **492
  passed in 8.17s**. Matches; unchanged from 57-04's count, consistent with a
  docstring + client-kwarg-only touch.

## Questions for User

None. (The two judgment calls the implementer flagged — the `relay_server/client.py`
touch and the `parse_terminal_answers` deletion — are both correct as argued: the MCP
requirement is unsatisfiable without the client carrying the field, and the parser's
only consumer was the retired bake, with the durable record living on the row.)
