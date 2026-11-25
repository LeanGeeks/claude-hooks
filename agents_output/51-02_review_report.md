# Review Report - 51-02 Relay: no escalation into the same chat

## Verdict: PASS

No issues. (No BLOCKER/HIGH/MEDIUM/LOW findings; one non-blocking note below.)

## Verification performed
- `py_compile` of app.py and reaper.py: OK. Relay suite in the foreground: 366 passed.
- Diff read in full against the task bullets, brd D9 and architecture §2.

## Completeness Check
- **At send (app.py ~652-697, 746-752):** the lookup now selects `telegram_chat_id`; `int(esc_inst["telegram_chat_id"]) == int(chat_id)` (`chat_id` = the sending installation's chat, line 625, which is also the row's stored chat) sets `same_chat_escalation` and leaves both `escalate_to_token_hash` and `escalate_at_str` as None, so both columns are inserted NULL. No raise, so no 422 and the response is unchanged. Info log is emitted after the insert and carries the message id. The two existing 422s (one-of-pair missing, token not bound) sit before the comparison and are untouched. The different-chat branch is the old code, only re-indented.
- **Reaper pass 4 (reaper.py ~1151-1176):** the guard sits after the target is resolved and before the child insert and send. The due-row SELECT includes `telegram_chat_id`, so comparing against the parent row's chat is correct: the parent's chat is the originating chat. The guard clears only `escalate_at` (`next_nudge_at` untouched), sends nothing, logs at info and `continue`s, so other due rows in the same pass are still processed. A failed clear is caught and logged and does not abort the pass.
- **Other writers (grep of `escalate_at` / `escalate_to_token_hash` under relay_server):** the only inserter is the send path; the only other writes are the three `escalate_at = NULL` clears in the reaper. There is no edit or update path, so self-escalation has no other way in.
- **Different-chat escalation:** unchanged; `test_send_different_chat_escalation_still_stored` plus the existing escalation tests stay green.

## Test quality (mutation-checked, backups in /tmp/rv, restored with cp; diff vs backup clean; `git status --short -- relay-server/` shows only the same 4 modified files)
- M1, send comparison forced False: `test_send_same_chat_escalation_not_stored` fails (1 failed).
- M2, reaper guard disabled: `test_reaper_clears_legacy_same_chat_escalation` fails.
- M3, reaper clear UPDATE replaced with a no-op: the legacy-row test fails.
- M4, `continue` removed from the guard: the legacy-row test fails (a copy is sent).
- The new tests assert real values (NULL columns, no backend send, no child row, `next_nudge_at` unchanged, the row not selected on the next tick), not just "no error".

## test_cancel_cascade.py edit
The edit preserves the intent. Both tests need the escalation to actually be stored, because they assert `escalate_at is not None` before the cancel (line 299) and that no `escalate_at` remains after it (line 344). Self-escalation would now be suppressed and the second test would pass vacuously. Escalating to a second installation on chat 4242 keeps the escalation stored, so those tests still check that cancel clears the pending escalation. The assertions are unchanged. The cascade tests that cover escalated copies (lines 85 and 352) do not use these fixtures and are untouched. The edit does not weaken them.

## Issues
None.

## Notes (non-blocking)
- The reaper's same-chat branch is exercised only through the "legacy row" test. That is sufficient, since send-time suppression makes the branch otherwise unreachable.

## Questions for User
None.
