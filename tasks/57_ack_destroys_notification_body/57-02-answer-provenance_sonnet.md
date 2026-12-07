# 57-02 — Client: escalated-answer provenance

**Status:** todo · **Depends on:** 57-01 · **Touches:** `.claude/hooks/` (listener), `tests/`

Task 56's client half. **Read first:**

- [brd.md](./brd.md): D5.
- [architecture.md](./architecture.md): §5.
- `.claude/hooks/questions_listen_lib.py`: `_answered_by` (`:1688`), the answer-line
  write site (search `**Answer:**`), the feed-event decode.
- `tasks/15_human_roles/15-05-escalation_opus.md` §3 — the blocking path's precedent
  (`(answered by …)` suffix, default-role title).
- `tests/test_unit_questions_listen.py` for the fixture style.

## Scope

1. When a feed event carries the `escalated` marker (57-01), the queue's answer line
   becomes `**Answer:** @ux (answered by <default role title>), …` — the asked-of role
   and the decider both visible. Title resolution mirrors 15-05; when no roles config
   resolves a title, fall back to the literal `Operator`.
2. Unmarked events render exactly today's `**Answer:** @ux …` — byte-identical.
3. **Tests**: a marked event writes the suffixed line; an unmarked event writes today's
   line; no marker field at all (old relay) behaves as unmarked.

## Constraints

- Effective against an old relay (field absent → today's behavior) — this task may
  deploy before the relay does.
- No relay edits. Hooks suite green: `python3 tests/run_all_tests.py --module
  questions_listen` then the full runner; record counts.

## Done when

- 56's "Done when" second bullet holds from the queue side: an operator decision on a
  copy is recorded as one, with the intended role still visible.
