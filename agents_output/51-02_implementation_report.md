# Implementation Report - 51-02 Relay: no escalation into the same chat

## Summary
At send, an escalation whose target installation's `telegram_chat_id` equals the originating chat is no longer stored (`escalate_to_token_hash` and `escalate_at` NULL; 200 as before; info log with message id). In reaper pass 4, a due row whose resolved target chat equals the row's chat has `escalate_at` cleared, sends nothing, logs at info and continues. Different-chat escalation is unchanged. No schema change.

## Files Created
None.

## Files Modified
- relay-server/relay_server/app.py — send path: lookup also selects `telegram_chat_id`; same-chat sets no escalation fields; info log after insert (id known then).
- relay-server/relay_server/reaper.py — `_escalation_pass`: same-chat guard after target resolution (before child insert/send); `next_nudge_at` untouched.
- relay-server/tests/test_relay_nudge_escalation.py — 3 new tests: send same-chat not stored + reaper never copies; send different-chat still stored; legacy same-chat due row cleared (no send, no child, nudge untouched, not selected next tick).
- relay-server/tests/test_cancel_cascade.py — two existing tests escalated to the installation's own token (same chat, now suppressed), which would no longer exercise the cancel-clears-escalate_at path. They now escalate to a second installation bound to another chat (`_other_chat_token`); assertions unchanged.

## Verification
- Compile: `python3 -m py_compile relay_server/app.py relay_server/reaper.py` PASS.
- Tests: `cd relay-server && ./.venv/bin/python -m pytest tests -q` -> 366 passed, 0 failed (363 baseline + 3 new).
- Pre-change check: ran the new tests against a /tmp copy with HEAD's app.py/reaper.py (PYTHONPATH=/tmp/r51): the same-chat send test and the legacy-row test FAIL (a copy is sent); the different-chat test passes (as expected, unchanged behaviour).

## Decisions
- Info log at send is emitted after the insert so it can carry the message id.
- Same-chat comparison in the reaper uses the parent row's `telegram_chat_id`.
- Edited test_cancel_cascade.py (outside the named test files) because the change legitimately invalidated its fixture; flagged here for the reviewer.

## Blockers
None.

## Questions for User
None.
