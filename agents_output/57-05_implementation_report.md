# Implementation Report - 57-05 Clients stop authoring terminal text

## Summary
Every client path that used to author Telegram text after creation is retired:
the listener's `_finalize`/`_finalize_text` PATCH (and the ack branch's chat
note) are deleted — watermarks, `_record_applied`, queue application and the
late-answer **queue** record all stay; the router's `finalize_message` /
`edit_message_text` compose-and-PATCH path is deleted, and its three callers in
`permission_request_hook.py` now close messages with `remove_inline_buttons`
only (the keyboard strip and the state-store records survive); the MCP `ask`
populates the send-time `provenance` payload field (`Q-NNN · workspace`),
notifications send none. 57-04's handed-over reaper docstring is updated
(comment-only). Relay suite untouched behaviorally: 492 passed.

## Files Created / Files Modified
- `.claude/hooks/questions_listen_lib.py` — deleted `_finalize`, `_finalize_text`,
  `_FINALIZE_TEXT_BUDGET`, `import html`; the three `_finalize` call sites
  (ack branch, feed apply, pending retry) now record only; `_apply` slimmed to
  `(error, late, already)` — its `written` return value and the
  `resolve_answer_text` call inside the write closure existed solely to compose
  the finalize text; module docstrings updated. Watermarks, `_record_applied`,
  queue application, `outcome="late"` recording unchanged.
- `.claude/hooks/telegram_permission_router.py` — deleted `finalize_message` and
  `edit_message_text` (the whole dead relay-finalize path; `edit_message_text`'s
  only production caller was `finalize_message`). `remove_inline_buttons`,
  `revoke_telegram_message`, `delete_message` unchanged.
- `.claude/hooks/permission_request_hook.py` — the three `finalize_message`
  callers reworked to cancel-only: `_finalize_agent_decision` (lost its `row`
  param and the 🤖 bake), `_finalize_on_terminal_win` (lost the
  `terminal_answers` scan — it fed only the bake), `_finalize_losing_groups`
  (keeps `answers` — the losing rows still record `reply_text` for the agent).
  Deleted with them: `parse_terminal_answers`,
  `TERMINAL_ANSWER_PLACEHOLDERS`, `TERMINAL_ANSWER_FALLBACK_TEXT` (production
  consumers all gone), `_ChildRecord.body` plus its orphaned
  `render_question_body` call (the send renders internally), the now-unused
  `render_permission_body` import and `import re`.
- `questions-mcp/questions_mcp_lib.py` — `ask` builds
  `provenance = f"{qid} · {ws_id}"` after the queue write and passes it through
  `_send_async_question` on both send attempts (primary + no-ladder retry);
  `notify` sends no provenance (no qid by definition); stale finalize docstring
  updated.
- `relay-server/relay_server/client.py` — `RelayClient.send_message` gains
  `provenance: str | None = None`, included in the POST body when set
  (mirrors `nudge_schedule`/`escalate_to_token` handling). **The only
  relay-server code touch** — required: the MCP lib reaches the relay through
  this client and the payload field cannot be populated otherwise. Server code
  (app/models/render/reaper logic) untouched; 57-03's
  `CreateMessageRequest.provenance` already stores it.
- `relay-server/relay_server/reaper.py` — `_cleanup_sweep` docstring only: the
  "hook's PATCH lands within a second" sentence replaced by the eager-webhook
  story (57-04's handed-over item).
- `.claude/hooks/questions_store.py`, `.claude/hooks/posttool_hook.py` —
  docstring/comment-only fixes where text described the deleted listener
  finalize / chat bake. Zero code change in either.
- Tests: `tests/test_unit_questions_listen.py` (finalize assertions reworked to
  no-edit + record assertions; crash-injection reworked — the apply→PATCH crash
  no longer exists, the ack crash point moved to its index write; new
  `test_no_client_path_can_double_the_answered_marker` running under **both**
  relay variants), `tests/test_integration_permission_request.py`
  (TestFinalizeMessage → "the dead path is deleted" + keyboard-strip routing;
  terminal-win/losing-group/agent-decision tests assert cancels, not PATCHes;
  new grouped-flow double-✅ regression through the real
  `remove_inline_buttons` against a fake client),
  `tests/test_unit_terminal_answers.py` (parse-tier tests removed with the
  parser; reducer + row round-trip kept), `tests/test_unit_questions_mcp.py`
  (new `TestSendProvenance`, 5 tests), `tests/test_unit_permissions_mcp.py`,
  `tests/test_unit_questions_diagnostics.py`, `tests/test_unit_questions_git.py`
  (stale finalize-edit assertions → no-edit assertions).

## Verification
- Compile/import: PASS — `python3 -m py_compile` over all changed files, both
  test trees, and a plain import of every touched client module.
- Hooks suite: **3617 passed, OK (skipped=4)** — `python3
  tests/run_all_tests.py` (full), ~278 s. The 4 skips are the pre-existing
  environmental ones noted in state.md for 57-02. Delta vs HEAD's 3636:
  **−19** (listener −2: two patch-failure tests guard deleted behavior, one
  crash test retired; integration −2: TestFinalizeMessage 4 → 2;
  terminal_answers −20: the parse-tier tests retired with the parser;
  questions_mcp +5: TestSendProvenance). No pre-existing failures observed.
- Relay suite: **492 passed** — `cd relay-server && ./.venv/bin/python -m pytest
  tests -q` (docstring + client-kwarg only, run twice during the work).
- Grep proof (done-when, D6):

```
$ grep -rn "finalize_message\|edit_message_text\|_finalize_text\|FINALIZE_TEXT_BUDGET" \
    --include="*.py" .claude/hooks questions-mcp relay-server/relay_server .claude/bin
(no matches)

$ grep -rn "\.edit_message(" --include="*.py" .claude/hooks questions-mcp
.claude/hooks/questions_ops.py:177:        client.edit_message(message_id, text=text)
```

  The one remaining call is the **withdraw** path (`questions_ops._send_text`,
  text replaces an already-closed message) — explicitly out of scope per P0-7,
  and an operator withdrawal, not a terminal answer edit. The listener, router
  and permission hook issue no Telegram text edit anywhere; the relay client
  lib's `edit_message` (PATCH-of-record surface, kept per architecture §1) has
  no caller left in `.claude/hooks`. Tests additionally pin the retirement at
  runtime (`assertFalse(hasattr(...))` on both retired router helpers).

## Decisions
- **`edit_message_text` legacy-use verdict: none exists.** Its only production
  caller was `finalize_message`, and every `finalize_message` caller edited
  relay messages — so there is no non-relay legacy use to keep, and both
  functions are deleted. The keyboard strip survives as plain
  `remove_inline_buttons` calls at the three caller sites (the single-flow
  terminal branch in `wait_for_response` already worked exactly that way, and
  its Telegram-tap strip stays as the old-relay degradation guarantee).
- **Provenance identifier: the real `Q-NNN`, allocated client-side before
  send.** `ask` writes the queue entry (step 2) before sending (step 5), so
  `qid` and `ws_id` (`store.workspace_id`) are both known at construction;
  provenance is `f"{qid} · {ws_id}"` (the D2 example shape, e.g.
  `Q-677 · hyppie-flow`). No relay-side assignment happens first, so no
  fallback identifier was needed. `notify` sends nothing in both modes:
  `qid=None` acks per D2, and fire-and-forget notifications have no qid either.
- **`relay_server/client.py` touched despite the "no other relay file" note** —
  that note (from 57-04's review) scoped the reaper docstring item; the MCP
  requirement cannot be met without the client carrying the field, and the
  client lib is the code clients import (`_ensure_relay_server_on_path`). The
  change is 5 lines mirroring the existing optional-field pattern; the relay
  suite is green at 492 and server behavior is unchanged (old clients never
  send the key; the model default is `None`).
- **Callers/helpers with no remaining purpose went too** (dead-code rule):
  `parse_terminal_answers` + the two terminal-answer text constants (fed only
  the retired terminal-win bake; `posttool_hook.reduce_tool_response` and the
  state-store field stay as the durable record), `_apply`'s `written` tuple
  element and its `resolve_answer_text` call (existed only for the finalize
  text; the store method itself stays — it documents `apply_answer`'s resolve
  rule and has its own store tests), `_ChildRecord.body` + the discarded
  `render_question_body` call in the grouped send loop (D8-protected output is
  unchanged — the send always rendered internally).
- **`install.sh` not run** (57-06's job); deployed hooks on h02 are unchanged
  by this work.

## Old-relay view for 57-07
With these clients against the still-deployed pre-epic relay (state.md
invariant 4, "new clients + old relay"), answers still reach sessions exactly
as before — delivery machinery untouched — and the chat no longer stubs.
An answered async ask keeps its full body; the old relay's cleanup sweep still
drops the `#unanswered` tag and the keyboard within its usual ~30 s pass, but
nothing appends a `✅`/`✍️` answer line and no provenance line appears (the old
relay has no answered render). An acked notification likewise keeps its alarm
text, loses the tag, and shows **no ack marker at all**. The blocking/grouped
flows close their messages as before (keyboards stripped), but terminal wins,
agent decisions and losing groups no longer bake an answer line into the chat.
Net for the release notes: during the mixed window nothing is destroyed, but a
missing `✅` does **not** mean the answer was lost — it means the relay hasn't
been updated yet; the window closes when 57-06 deploys the relay and 57-07
installs these clients on the remaining machines.

## Blockers
None.

## Questions for User
None. (The `relay_server/client.py` touch and the `parse_terminal_answers`
deletion are the two judgment calls worth a glance in review; both are argued
under Decisions.)
