# 57-05 — Clients stop authoring terminal text

**Status:** todo · **Depends on:** 57-04 · **Touches:** `.claude/hooks/`, `questions-mcp/`, `tests/`

Required in the same landing as 57-04, not a follow-up: a second author after the
eager edit is at best a conflicting write and at worst a persisted double marker
(architecture §6). **Read first:**

- [brd.md](./brd.md): D2, D6; [state.md](./state.md) P0-2, P0-6, invariant 4.
- [architecture.md](./architecture.md): §2 (the provenance field), §6, §7.
- `.claude/hooks/questions_listen_lib.py`: `_finalize` (`:1696`), `_finalize_text`
  (`:1728`), `_record_applied`, `_advance_watermarks`, the late-answer path.
- `.claude/hooks/telegram_permission_router.py`: `finalize_message` (`:1131`), its
  callers, and `edit_message_text`'s transport (trace it).
- `questions-mcp/questions_mcp_lib.py`: the ask/notify send path (payload construction).
- `tests/test_unit_questions_listen.py` and the router test module.

## Scope

1. **Listener**: delete `_finalize`'s `edit_message` PATCH and `_finalize_text`
   entirely (dead code rule). Watermarks, `_record_applied`, queue application, and
   late-answer **queue** recording all stay. The late chat note is dropped (P0-6).
2. **Router**: `finalize_message` no longer composes `body + ✍️/✅ answer`, edits
   text, or strips buttons for answered relay messages — the webhook (57-04) owns all
   of it. Trace `edit_message_text` and `remove_inline_buttons`; remove the relay
   finalize path; keep a non-relay legacy use only if one genuinely exists (say so in
   the report either way).
3. **MCP**: populate the optional `provenance` payload field at send —
   `Q-NNN · workspace` when a qid exists, nothing for `qid=None` acks.
4. **Tests**:
   - listener: finalize performs **no** edit call; watermarks and `_record_applied`
     still advance; a late answer is recorded in the queue with no chat interaction;
   - router: the answered-relay path performs no compose/edit (Fake Telegram client);
   - **double-✅ regression**: a message whose text already carries the webhook's
     answered render keeps exactly one marker after any client path runs;
   - MCP: the payload carries `provenance` when expected.
5. Note in the report what an old relay now looks like from these clients (invariant 4:
   body kept, tag dropped, no `✅`) for the 57-07 release notes.

## Constraints

- No behavior change for the grouped/blocking delivery machinery — answers still reach
  sessions exactly as today; only the chat-edit authorship changes.
- Hooks suite green (`python3 tests/run_all_tests.py`), counts recorded; relay suite
  untouched.
- `./install.sh --yes` re-run is **57-06's** job, not yours.

## Done when

- D6 holds: no client issues a terminal text edit anywhere in the repo (grep-level
  verifiable), and the double-marker regression test exists and passes.
