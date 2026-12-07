# 57-01 — Relay: the escalation banner and the answer marker

**Status:** todo · **Depends on:** — · **Touches:** `relay-server/` only

Task 56's relay half. **Read first:**

- [brd.md](./brd.md): D4, D5, D8, out-of-scope.
- [architecture.md](./architecture.md): §5, §7.
- [`tasks/56_unmarked_escalation_copy.md`](../56_unmarked_escalation_copy.md): the full problem record and the banner wording source.
- `relay_server/reaper.py`: `_escalation_pass` (~`:1046`), `body_text` construction (~`:1176`), child send (~`:1243`), `_insert_child` (~`:1207`).
- `relay_server/app.py`: `_apply_text_answer` (~`:2855`), the escalated branch of `_handle_callback_query` (~`:2995`), `_format_answer_rows` (~`:1357`).
- `relay_server/render.py`: `render_body` — which you must NOT touch.
- `relay-server/tests/conftest.py` and the reaper/webhook tests for the `FakeTelegramBackend` style.

## Scope

1. **Banner** in `_escalation_pass`: prepend to `body_text` (before send, after
   `render_body`) one line, then a blank line, then the rendered body. Wording and the
   humanization rule are brd D4; the elapsed value comes from the payload's
   `escalate_after_sec`. Keep it outside `render_body` (P0-4).
2. **Humanize helper** for the duration (`24h`, `48h`; never `86400`) — small, tested,
   placed where the reaper's other text helpers live.
3. **`escalated` marker**: in both parent-attribution branches, add `escalated: True`
   to the answer dict passed to `_record_answer`; answers on a parent itself never get
   it. `_format_answer_rows` passes the field into the feed event (absent for old rows
   and old relays).
4. **Tests** (`relay-server/tests/`, existing files or one new `test_escalation.py`):
   - the child's sent text starts with the banner and keeps the body after it; the
     parent's renders and any nudge text do not contain it;
   - duration renders humanized from `escalate_after_sec`;
   - the retried-send path (existing child, `tg_msg_id = 0`) carries the banner;
   - a button tap and a typed reply on a child record the parent's `answer_json` with
     `escalated: true`, and the feed row carries it; a direct answer on the parent does
     not;
   - `cancel_escalated_children`'s losing-copy edit keeps the banner (56 "not changed").

## Constraints

- `render_body`, `nudge_text`, and the sweep are untouched.
- No schema change (P0-5); the feed field is optional in both directions.
- Relay suite green: `cd relay-server && ./.venv/bin/python -m pytest tests -q`; record
  the baseline count before you start and the new count in the report.
- **No deploy** (57-06). No client-side edits (`.claude/`, `questions-mcp/`).

## Done when

- D4 and D5's relay halves hold; D8 holds (a message that never escalates renders
  byte-identically — pin with a test).
