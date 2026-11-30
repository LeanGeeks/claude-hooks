# 51-02 — Relay: no escalation into the same chat

**Status:** ready · **Depends on:** —
**Read first:** [brd.md](./brd.md) §1, D9 · [architecture.md](./architecture.md) §2 · `relay-server/relay_server/app.py`
~`:640-690` (escalation fields on send) · `relay-server/relay_server/reaper.py` `_escalation_pass` (`:1046`) ·
`tasks/46_questions_withdraw_and_claims/46-01-relay-cancel-cascade-and-ladder-cap_sonnet.md` (escalated copies)

## Background

Q-613's ask carried `escalate_to` for `@htl`, which on h02 falls back to the operator, i.e. the same installation
and chat. So #9395 was a second copy of the question in the same chat. The nudge ladder already reminds within
a chat; a copy adds nothing but a second keyboard.

## Scope

- **On send:** when the escalation target installation's `telegram_chat_id` equals the originating chat, store
  no escalation (`escalate_to_token_hash` and `escalate_at` `NULL`). The send succeeds with the same response as
  today; log at info. The existing 422s (one of the pair missing, token not bound) are unchanged.
- **In the reaper's pass 4:** for a due row whose resolved target chat equals the row's chat, clear
  `escalate_at`, send nothing, log at info, continue. This covers rows stored before the deploy.
- Escalation to a *different* chat is unchanged.

## Tests

`relay-server/tests/test_relay_nudge_escalation.py` (or `test_reaper.py`, whichever already covers pass 4):

- A send whose escalation target is bound to the same chat stores no `escalate_at`, and the reaper never sends a
  copy.
- A row stored with `escalate_at` due and a same-chat target (built directly in the database, as before the
  fix): one reaper tick clears `escalate_at`, inserts no child row, makes no backend send, and the next tick does
  not select it.
- A different-chat target still escalates exactly as today (keep the existing tests green and unchanged).

## Done when

- The relay suite is green. No deploy (51-08).
