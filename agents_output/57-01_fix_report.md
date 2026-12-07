# Fix Report - 57-01

## Fixes Applied

- **Fix 1 (review LOW #2)** — `relay-server/pyproject.toml`: added
  `asyncio_default_fixture_loop_scope = "function"` under `[tool.pytest.ini_options]`,
  between the existing `asyncio_mode` and `testpaths` lines (matching the file's
  lowercase `key = "value"` style). Pins the fixture loop scope to the current
  behavior, silencing the pytest-asyncio deprecation warning from the rebuilt
  python 3.14 venv and immunizing the suite against a future default flip.
- **Fix 2 (review LOW #3)** — `relay-server/relay_server/app.py` (~line 3012):
  moved `escalated_answer = {**answer, "escalated": True}` from the top of the
  `if parent_id is not None:` branch to inside the
  `if parent is not None and parent["state"] == "open":` block, immediately
  before its only use in `_record_answer`. The D5 comment (app.py:3015-3017)
  moved with it and was re-indented 8→12 spaces with the line. `parent` is now
  loaded first; on the stale-copy path the dict is no longer constructed at all.
  No logic change: `wrote` is still assigned in both branches, so the ack
  message logic and everything below is byte-identical in behavior.

## Verification

- Compile: PASS (`python3 -m py_compile relay-server/relay_server/app.py`; the
  pyproject.toml change is not Python and was validated by the suite run picking
  up the ini option).
- Relay suite: **457 passed in 7.74s** (`cd relay-server && ./.venv/bin/python -m pytest tests -q`).
  Warning gone: **yes** — grep of the full run output for `warning|deprecat`
  returns nothing.

## Decisions / Notes

- Moved the D5 comment together with the `escalated_answer` construction rather
  than leaving it above the `_load_open_message_any` call: the comment explains
  why the dict is copied-not-mutated, which describes the construction, and it
  still reads correctly inside the open-parent block ("the plain branch below").
- LOW #1 (state.md status flip in the diff) intentionally untouched — per
  instructions it is orchestration bookkeeping, not part of these fixes.
- Nothing else in the working tree was modified.

## Blockers

None.
