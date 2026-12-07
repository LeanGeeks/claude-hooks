# Implementation Report - 57-03 Relay: the answered render composes

## Summary
The answered render is now a pure function of the row: `render_body` gained a
keyword-only `answer` and, for `state == "answered"` with an answer in hand,
composes `strip_tag(payload["text"])` + blank line + `✅ <label>` / `✍️ <text>`
(+ optional italic `provenance` from the payload), clipped by the existing
brd §2.6 length guard. `render_body_row` feeds the row's own `answer_json` in,
which makes the reaper cleanup sweep — its first live consumer — turn an
answered `render_dirty` row into body + answer line instead of body-only,
without any sweep logic change (SELECT gains `answer_json`, the render call
becomes `render_body_row(row)`). Send-time `provenance` is an optional string
on `CreateMessageRequest`, stored via the existing `payload_json` dump; no
schema change, no webhook-edit wiring (57-04 untouched).

## Files Created / Files Modified
- `relay-server/relay_server/render.py` — the compose: `_answer_marker_and_text`
  (button / button_multi joined labels / typed fallthrough; extra `answer_json`
  keys like `escalated` ignored), `_compose_answered` (marker + provenance
  derived at render time, answer clipped to the Telegram budget, provenance
  HTML-escaped), `_row_answer` (degrade-to-None decode of the row's
  `answer_json`), `render_body(..., *, answer=None)` and `render_body_row`
  passing it; `_with_tag` refactored into `_with_suffix` (byte-identical
  logic, now shared by tag and answer-line fitting); `_esc` and the ✅/✍️
  prefixes moved here as the one renderer's definitions.
- `relay-server/relay_server/app.py` — imports `_esc`/`_REPLY_PREFIX`/
  `_SELECTED_PREFIX` from render (local copies and the now-unused
  `import html` removed); `_answer_line` deleted — the group finalize at
  `_finalize_group_if_complete` renders through `render_body_row(m)` alone,
  which composes the same bytes it used to append by hand.
- `relay-server/relay_server/models.py` — `CreateMessageRequest.provenance:
  str | None = None` (opaque, optional, lands in `payload_json` via the
  existing `model_dump_json`).
- `relay-server/relay_server/reaper.py` — `_cleanup_sweep`: SELECT gains
  `answer_json`; the render is `render_body_row(row)`; docstring updated.
- `relay-server/tests/test_render_answered.py` — new: 16 tests (compose shapes,
  ack marker-only, provenance present/escaped/absent, long answer clipped,
  long body trimmed keeping the answer, answer-less answered row, extra-key
  tolerance, byte-idempotence + no payload mutation, cancelled/expired/open
  regressions, and two full-stack sweep tests through the real webhook +
  `reaper_tick` with `FakeTelegramBackend`).
- `relay-server/tests/test_reaper.py` — the two `test_record_answer_hole_*`
  pins updated from the old body-only sweep render to the composed render
  (`"Allow the deploy?\n\n✅ Yes"`, `"What should I name it?\n\n✍️ call it
  foo"`); they pinned exactly the behavior this task replaces.

## Verification
- Compile/import: PASS (`py_compile` on all changed files; `import
  relay_server.app/.reaper/.render/.models` clean).
- Relay tests: baseline 457 passed, after 473 passed (16 new, 0 failures,
  0 pre-existing failures) — `cd relay-server && ./.venv/bin/python -m pytest
  tests -q`.

## Decisions
- **Seam.** Exactly as scoped: `render_body_row(row)` reads `answer_json` off
  the row and passes it to `render_body`'s new keyword-only `answer`; the
  compose branch gates on `state == "answered" and answer is not None`, so
  PATCH-of-record (`render_body(payload, state)` on an answered row) still
  renders a stub without stacking a second `✅` (invariant 4), and a cancelled
  grouped member that still carries a provisional `answer_json` cannot compose.
- **Grouped finalize.** Its old hand-appended `_answer_line` is replaced by the
  shared compose. Byte-parity for all current inputs is pinned by the existing
  exact-text pins (`Q{i}\n\n✅ Yes`, `&lt;b&gt;A &amp; B&lt;/b&gt;` escaping),
  which pass unchanged; `button_multi` joins labels with `", "` pre-escape,
  matching the deleted helper. The only output differences arise from *new*
  inputs (a populated `provenance` field; renders that previously exceeded
  Telegram's cap and were rejected outright).
- **Clip budget.** "The existing length-guard budget" = brd §2.6's
  `TELEGRAM_TEXT_LIMIT` machinery: the answer yields room first (clipped with
  `…` when the body can't absorb it), then `_with_suffix` — the generalized
  `_with_tag` — trims an over-long body at a safe boundary rather than dropping
  the answer line. Provenance is never clipped; it is sender-chosen and
  escaped.
- **Ack label.** Nothing special-cased: the ack notification's `answer_json`
  carries `label: "Acknowledge"` from its own keyboard button, so the ordinary
  button branch renders `✅ Acknowledge`; with no `provenance` in the payload
  the suffix is marker-only, exactly as D2 requires.
- **Sweep change.** Minimal by design: one SELECT column and one call-site
  token; the sweep's edit/flag-clearing logic is untouched.

## Blockers
None.

## Questions for User
None.
