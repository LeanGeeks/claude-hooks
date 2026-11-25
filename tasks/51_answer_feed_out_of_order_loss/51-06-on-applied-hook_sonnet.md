# 51-06 — A hook after an applied answer (optional)

**Status:** optional · blocked on state.md **P0-5** · **Depends on:** 51-03
**Read first:** [brd.md](./brd.md) R7, D10 · state.md P0-5 · `tasks/23_async_questions/state.md` invariant 8 ·
hyppie-flow `docs/analysis/2026-11-25-pm-tick-loop-review.md` F2 (the loop-side half)

## Do not start this task until P0-5 records the operator's choice.

The manager asks the operator, records the answer in state.md P0-5, and then either marks this task `skipped`
(choice a) or rewrites the Scope below for choice (b) or (c) before spawning an implementer.

## Background

After the hand recovery, Q-613 was resolved in the queue file, but hyppie-flow's loop waits for its next
hygiene tick (up to 3 h) to notice. Spec rev 2 proposed `[questions] on_applied = "<command>"` in
`roles.toml`, run with the qid, the relative path and the relay id.

## Scope, if P0-5 is (b) — machine-local hook (recommended shape)

- `[questions_listen] on_applied = ["argv", "..."]` in the listener's own config file. It is an argv list,
  never a shell string, and is never read from a workspace file.
- It runs after a successful apply (outcome `applied` or `late`; not `already`, not `acked`). The environment
  carries `QUESTIONS_QID`, `QUESTIONS_REL_PATH`, `QUESTIONS_RELAY_ID`, `QUESTIONS_WORKSPACE_ID`.
- It is detached and time-bounded (e.g. 10 s, then killed), and its exit status is only logged. It can never
  delay or fail an apply, a watermark advance, or the loop.
- Epic 23 invariant 8 is amended in writing in `tasks/23_async_questions/state.md` and in `docs/async-questions.md`.

## Tests (for b)

- The hook runs once per applied answer, with the environment above.
- It does not run for `ALREADY`, an ack, or a `pending` outcome.
- A hook that hangs is killed at its bound and the loop carries on.
- A hook that fails does not change the outcome.
- A `roles.toml` that contains `on_applied` runs nothing.
