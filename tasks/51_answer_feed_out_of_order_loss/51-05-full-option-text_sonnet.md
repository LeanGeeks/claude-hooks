# 51-05 — The recorded answer is the full option text

**Status:** todo · **Depends on:** 51-03
**Read first:** [brd.md](./brd.md) R5, D8 · [architecture.md](./architecture.md) §8 ·
`tasks/23_async_questions/state.md` invariants 5, 11 · `questions-mcp/questions_mcp_lib.py:278-285` (button labels) ·
`.claude/hooks/questions_store.py` (the frame's `**Options:**` rendering ~`:1533`, `apply_answer`,
`render_answer_block`, the inline sanitiser) · `.claude/hooks/questions_listen_lib.py` (`process_answer`, `_apply`,
`_finalize_text`, `PendingApply`, the pending retry)

## Background

Telegram caps button text at 64 characters, so the button label is `"<n>. " + option[:64]`. The relay reports
that label as `answer_text`, and the listener writes it into the queue file. Q-613 now reads "1. (a)
Fresh-load determinism is the criterion; amend 101-001's pro".

## Scope

- `process_answer` passes the row's `option_idx` to `apply_answer`; `PendingApply` carries it (optional) so a
  retry resolves the same way.
- `apply_answer(…, option_idx=None)` resolves the full option from the located entry's `**Options:**` list when
  item `option_idx + 1` exists **and** starts with the label's text (architecture §8). Otherwise it writes the
  text it was given, as today.
- The listener's finalize text uses the text actually written.
- Text replies (`option_idx` absent) are unchanged byte for byte.
- No change to the relay, to the button labels, or to the frame format.

## Tests

- A 120-character option answered by button: the queue file has the full option, and the finalize text has it
  too (within the budget).
- **Mismatch:** an `option_idx` whose option does not start with the label (simulating an index shift). The label
  is written, not the wrong option.
- `option_idx` out of range, or no `**Options:**` list: the label is written.
- **A hostile option text** (heading, status token, answer-block field) stays inert (invariant 11; reuse the
  existing hostile-input fixtures).
- A pending retry of a button answer resolves the full text.
- A text reply is unchanged.

## Done when

- The hooks suite is green.
