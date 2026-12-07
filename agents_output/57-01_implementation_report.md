# Implementation Report - 57-01 Relay: escalation banner + answer marker

## Summary
Implemented the relay half of task 56 inside epic 57: `_escalation_pass` now prepends
the brd-D4 banner (duration humanized from the payload's `escalate_after_sec`) to the
child's `body_text` before the send, and `cancel_escalated_children`'s losing-copy edit
keeps the banner. Both parent-attribution branches (`_apply_text_answer`, the escalated
branch of `_handle_callback_query`) record `escalated: True` in the parent's
`answer_json`, and `_format_answer_rows` carries it into the feed (key absent for
unmarked/old rows). New `tests/test_escalation.py` (16 tests) covers every case the
task lists; suite green 441 → 457.

## Files Created
- `relay-server/tests/test_escalation.py` — 16 tests: banner wording pinned byte-for-byte
  (24h/48h forms, never raw seconds); humanize helper unit tests (h/m/s, hours-over-days);
  child text = banner + rendered body (tag and keyboard intact, banner never persisted
  into payload); parent renders + nudge text banner-free; retried send (tg_msg_id=0)
  carries the banner; button tap and typed reply on a child mark the parent's
  `answer_json` and the feed row; direct answer on the parent has no marker;
  `cancel_escalated_children`'s edit keeps the banner; D8 pin (a plain message renders
  byte-identically and a full reaper tick touches nothing).

## Files Modified
- `relay-server/relay_server/reaper.py` — added `humanize_duration` and `escalation_banner`
  beside `nudge_text` (where the module's other text helpers live) and the
  `_ESC_BANNER_TAIL` wording constant. `_escalation_pass` prepends
  `escalation_banner(original_payload) + "\n\n"` to `body_text` after `render_body`
  (`original_payload = payload_for(row)` hoisted above the empty-body check — pure
  function, semantics unchanged). `cancel_escalated_children` prepends the same banner to
  the losing copy's cancel edit (56 "not changed": the banner stays on a cancelled copy).
- `relay-server/relay_server/app.py` — the escalated branch of `_apply_text_answer`
  passes `{"text", "via", "escalated": True}` to `_record_answer`; the escalated branch
  of `_handle_callback_query` passes `{**answer, "escalated": True}` (copied, not
  mutated, so the plain branch below stays marker-free). `_format_answer_rows` adds
  `escalated: True` to the feed entry only when the stored answer carries it — the key
  stays absent otherwise, so unmarked rows serialize byte-identically to today.
- `relay-server/tests/test_cancel_cascade.py` — three assertions that pinned the losing
  copy's edit text as the bare body now expect `banner + "\n\n" + body` (via the
  production `escalation_banner`); the wording itself is pinned byte-for-byte in
  `test_escalation.py`. This is the deliberate posture change the task mandates (56
  "not changed"), not a test weakening.

Not touched, per constraints: `render.py` (`render_body`), `nudge_text`, the cleanup
sweep, `db.py`/`models.py` (no schema change), everything outside `relay-server/`.

## Verification
- Compile/import: PASS — `python3 -m py_compile` on `reaper.py`, `app.py`,
  `tests/test_escalation.py`, `tests/test_cancel_cascade.py`; modules import and the
  helpers smoke-run correctly (`humanize_duration(86400) == "24h"`, banner matches D4
  wording exactly).
- Relay tests: baseline **441 passed** before, **457 passed** after
  (`cd relay-server && ./.venv/bin/python -m pytest tests -q`; the 16 new tests plus the
  three updated cancel-cascade assertions; no pre-existing failures). Note: the suite
  command initially could not run at all — `.venv` was built against python3.12, which
  the OS upgrade to python3.14 removed, so I rebuilt `.venv` in place with
  `/usr/bin/python3 -m venv .venv` + `pip install -r requirements.txt pytest
  pytest-asyncio -e .` before recording the baseline. The rebuilt venv emits a
  pytest-asyncio "asyncio_default_fixture_loop_scope unset" deprecation warning (a
  pyproject config gap surfaced by the newer package versions); it is a warning only,
  all tests pass.
- Installed (install.sh --yes re-run): not applicable (no deploy per task). No
  client-side files touched; `git diff` reviewed — no dead code, no debug statements,
  no misindented blocks.

## Decisions
- **The banner is derived, never stored** (P0-2's spirit): `render_body` and
  `payload_json` stay banner-free; both the send and the cancel edit build the line
  fresh from the stored payload, so no re-render path can double it (invariant 1).
- **Humanization prefers hours over days**: 86400 → `24h`, not `1d`, so the rendered
  banner matches the BRD's pinned wording (`24h`/`48h` examples); then minutes, then
  seconds.
- **Missing/invalid `escalate_after_sec` degrades to a durationless banner**
  ("⏳ No answer in time — …") rather than inventing a number. Unreachable for real
  rows (the create path stores the request's model dump, and `escalate_at` is only set
  when the field was supplied); it exists for corrupt/hand-edited rows. Covered by
  unit tests.
- **Feed key absent, not null**: `_format_answer_rows` inserts `escalated: True` only
  for marked answers, so old rows and answers on the row itself serialize exactly as
  before (D8/P0-5, both degradation directions).
- **`{**answer, "escalated": True}` in the callback branch** because the same `answer`
  dict object flows into the plain (non-escalated) branch below; copying avoids
  coupling the two paths.
- The three `test_cancel_cascade.py` assertions use `escalation_banner({})` (the
  durationless form, since their hand-inserted children lack the field) rather than a
  literal — their subject is the cascade, not the wording, which `test_escalation.py`
  pins byte-for-byte.

## Blockers
None.

## Questions for User
None.
