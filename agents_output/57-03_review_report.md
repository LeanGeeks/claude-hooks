# Review Report - 57-03 Relay: the answered render composes

## Verdict: PASS

One MEDIUM finding (an unclipped pathological input class can silently drop the
answer line from the chat) — it does not break any tested requirement, D1/D2
hold in the tested envelope, and the body is never lost. Recommend fixing the
clip clamp in the 57-04 pass, whose eager edit reuses this render on the hot
path. Everything else verified clean.

## Completeness Check

| Requirement | Status | Evidence |
|---|---|---|
| Scope 1 — compose in `render.py`: body + blank line + `✅ <label>` / `✍️ <text>`, clipped, + optional italic provenance | Met | `render.py:181-213` (`_compose_answered`), `render.py:162-178` (`_answer_marker_and_text`), wired through `render_body` (`render.py:216-237`) and `render_body_row` (`render.py:240-247`) |
| Scope 1 — `qid=None` acks render marker-only, no provenance | Met | Ack button label `"Acknowledge"` comes from the sender's own keyboard (`questions-mcp/questions_mcp_lib.py:272`); `_record_answer` stores it as a plain button answer (`app.py:2990-2995`) → `✅ Acknowledge`; no `provenance` key on such payloads → `prov_line=""` (`render.py:198-201`). Pinned by `test_ack_notification_renders_marker_only` |
| Scope 1 — answered row without `answer_json` renders as today (body, untagged) | Met | `render.py:233` gates the compose on `state == "answered" and answer is not None`; `_row_answer` degrades missing/empty/corrupt to `None` (`render.py:142-159`). Pinned by `test_answered_row_without_answer_json_renders_body_untagged`, including the PATCH-of-record rationale |
| Scope 2 — idempotence, nothing writes `payload["text"]` (P0-2) | Met | The compose builds fresh strings only; the only `payload["text"]` writers in app.py are PATCH-of-record (`:881`) and cancel's caller-supplied `end_text` (`:1030`), both pre-existing and neither derives from the compose. Pinned by `test_render_is_byte_idempotent_and_mutates_nothing` (deepcopy snapshots) and the sweep test's second tick (`test_render_answered.py:342-349`) |
| Scope 3 — send-time `provenance` on the create model, stored in payload, opaque | Met | `models.py:69` (`provenance: str | None = None`); lands in `payload_json` via the existing `body.model_dump_json()` (`app.py:648`). No other model semantics touched; no schema change (`db.py` untouched; `answer_json TEXT` pre-exists at `db.py:44`) — P0-5, D7 hold |
| Scope 4 — tests: button / typed / ack / long-answer clip / provenance present+absent / answer absent / idempotence / sweep / cancelled+expired regression | Met | `tests/test_render_answered.py` — 16 tests; the two sweep tests are genuinely full-stack: real `POST /v1/messages`, real callback webhook tap, then `reaper_tick` against `FakeTelegramBackend`, asserting exact text, `keyboard=None`, flag cleared, no re-edit on a second tick |
| Constraint — open-state behavior unchanged (D8: create, nudge, cancel, expiry) | Met | `_with_suffix(body, TAG_LINE)` is line-for-line the old `_with_tag` (verified against `git show HEAD`); compose fires only for `state=="answered"` with an answer. All non-answer `render_body` call sites pass literal/row states ≠ answered: create `app.py:774`, PATCH `:886`, cancel `:1059`, nudge `reaper.py:1240`, losing-copy cancel `reaper.py:441`, expiry `reaper.py:594` |
| Constraint — no webhook-edit wiring (57-04 untouched) | Met | `_record_answer` (`app.py:1499-1559`) still makes no Telegram call; the "considered and rejected … Do not reintroduce" comment (`app.py:1527-1530`) is untouched, as scope requires; `_apply_text_answer` (`:2846-2907`) and `_handle_callback_query`'s non-grouped branch (`:3042-3052`) end at `_record_answer` + `_cancel_escalated_children` with no edit. Sweep test asserts the tap itself made no `edit_message` call |
| D8 — grouped finalize byte-parity after `_answer_line` deletion | Met | Empirically verified (reconstructed the old `_answer_line` + old `render_body_row` from `git show HEAD` and diffed against the new compose across 12 input shapes — button, missing/None label, hostile `&<>` labels, multi join incl. hostile labels/empty/None-labels, typed incl. empty/missing/None text, hostile bodies): 0 diffs. Escaping is character-wise and `", "`/the marker contain no escapable characters, so join-then-escape ≡ escape-then-join. All finalize members provably hold a non-NULL, dict-shaped `answer_json` (guard `_member_answered`, `app.py:1836-1846`; re-load after flip at `app.py:1908`; writers only ever `json.dumps(dict)`) |
| B — `_with_tag` → `_with_suffix` refactor byte-identical | Met | See above; `render.py:253-266` vs HEAD |
| C — idempotence / no-persist (P0-2) | Met | See Scope 2 |
| D — clip budget | Partially | Arithmetic traced and probed (see Issue 1): the answer yields room first and `_with_suffix` trims the body at a safe boundary; provenance is never ellipsis-clipped; a long body + short answer keeps the marker (probed: body=4090 + "ok" → 4096 chars, marker present). But an answer/provenance whose *escaped* length alone exceeds the cap silently drops the whole suffix |
| E — degradation/edge shapes | Met | `answer_json` absent → body-only (`_row_answer`); `escalated: True` ignored (`render.py:167-170` + `test_answer_json_extra_keys_are_ignored`); `qid=None` ack → `✅ Acknowledge`; PATCH-of-record passes no answer → answered-row PATCH never stacks a second marker (`app.py:886`, invariant 4's PATCH side); open grouped members with provisional `multi_pending` answers keep the tag, no line (state gate; `test_open_row_with_provisional_answer_still_tagged`; protects the untouched callers at `app.py:2702/2796/2833`) |
| F — sweep change minimal; pins reflect new correct behavior | Met | `reaper.py` diff = 1 import token + 1 SELECT column (`:741`) + `render_body_row(row)` (`:759`) + docstring; edit body (`:762-786`) and flag-clearing regardless of outcome (`:788-799`) untouched. The two `test_reaper.py` pins (`:1283-1285`, `:1323-1324`) now assert the composed render (`"Allow the deploy?\n\n✅ Yes"`, `"What should I name it?\n\n✍️ call it foo"`) with TAG-absent and keyboard assertions retained — strengthened, not weakened |
| G — models.py | Met | Optional, opaque, no length/validation semantics beyond `str | None`; only new field; no DB change anywhere in the diff |
| Counts | Met | 457 → 473 (+16 new, all in `test_render_answered.py`); suite green |

## Issues Found

### Issue 1: [severity: MEDIUM] An escaped-oversized answer or provenance silently drops the entire answer line
- **File:** `relay-server/relay_server/render.py:210` (the `0 <= room` guard) with `render.py:263-265` / `render.py:280-281` (the `cut is None → return body` fallback).
- **Problem:** `room` is computed from the *unescaped* answer length, but the suffix is measured *after* `_esc` inflation. When `room < 0` (body ≈ >4091 chars) the answer is not clipped at all, and when the body is short the room is huge — in both cases an answer whose escaped length alone exceeds `TELEGRAM_TEXT_LIMIT` makes `LIMIT - len(suffix)` ≤ 0, `_safe_cut` returns `None`, and `_with_suffix` falls back to the bare body: **no marker, no answer, no provenance in the chat**, with `render_dirty` cleared regardless so nothing ever retries into a better outcome. Probed empirically: an all-`&` typed answer of 818 chars renders fully (4096 chars, marker kept); **819 chars renders as body-only**. A `provenance` of ≥ ~4085 chars likewise erases marker and provenance both. The review focal asks that clipping "never … drop the marker"; this input class can. Reachability is narrow but real: typed replies go up to Telegram's own 4096-char cap, and `provenance` has no length bound in the model (`models.py:69`). D1 still holds (the body is always preserved; the answer survives in `answer_json`/queue), and the grouped-finalize variant of this input *failed its edit outright* before this task, so this is not a D8 regression.
- **Fix:** Clamp the clip, not just the guard: `if room < len(raw): raw = raw[:max(room, 0)].rstrip() + _ELLIPSIS` — bounding the answer contribution to `sep + marker + ellipsis`. That alone still lets an oversized `provenance` drop the suffix, so also decide the give-up order in `_with_suffix`'s `cut is None` branch for this call path (e.g. drop `prov_line` first, keep the marker line), or bound `provenance` at the model. Any of these keeps the marker unconditional, which is what D2/invariant 1 actually need. Reasonable to land with 57-04, which puts this render on the tap-time hot path.

### Issue 2: [severity: LOW] Empty-string `answer_json` group member would finalize differently than before
- **File:** `relay-server/relay_server/app.py:1914` vs deleted `_answer_line` (HEAD).
- **Problem:** For a member whose `answer_json` is `""`, the old finalize rendered `body + "\n\n✍️ "` (empty answer fell to `{}` → typed branch); the new code renders body-only (`_row_answer` treats falsy as absent). I could not construct a reachable path: `_member_answered` (`app.py:1836-1846`) requires non-NULL `answer_json` on every member before the flip, and all three writers (`app.py:1542`, `:1784`, `:1822`) always write `json.dumps(dict)` — never `""`; the column default is NULL. Recorded so the divergence is known, not because it fires.
- **Fix:** None needed; optionally note it in the compose comment.

## Code Quality Notes

- `_answer_marker_and_text`'s `str(...)` coercions are strictly more defensive than the old helper (`_esc(3)` would have raised); no working input renders differently.
- `_esc(marker + raw)` escapes an already-safe marker — harmless, and it preserves the old byte order (`"✅ " + esc(text)`) because escaping is character-wise.
- The compose/test layers are cleanly separated: dict-shaped rows in unit tests, real sqlite rows via the webhook in the sweep tests. The idempotence test's deepcopy snapshots plus the second-tick assertion give invariant 1 real coverage, not just a comment.
- The state gate (`state == "answered" and answer is not None`) is what makes the untouched `render_body_row` callers at `app.py:2702/2796/2833` (multi-select toggle, grouped highlight, grouped reply — all on *open* rows with provisional `answer_json`) behave exactly as before. Worth keeping in mind when 57-04 wires the eager edit: those paths must keep rendering open-state.
- `import html` removal from app.py is genuinely safe (zero remaining `html.` references); render.py owns the escape now, matching the "one renderer" invariant.
- The docstrings are unusually good — `_compose_answered`'s clip rationale and `_row_answer`'s degradation contract say what the code does and why.

## Test Run

- `cd relay-server && ./.venv/bin/python -m py_compile relay_server/{render,app,models,reaper}.py tests/{test_render_answered,test_reaper}.py` → COMPILE OK
- `./.venv/bin/python -c "import relay_server.app, relay_server.reaper, relay_server.render, relay_server.models"` → IMPORT OK
- `cd relay-server && ./.venv/bin/python -m pytest tests -q` → **473 passed** in 7.75s (matches the recorded 457 → 473; `tests/test_render_answered.py` alone: 16 passed)
- Custom parity probe (old `_answer_line` + old `render_body_row` reconstructed from `git show HEAD`, diffed against the new compose over 12 grouped-finalize input shapes): 0 differences; boundary probes for Issue 1 as reported above.

## Questions for User

1. Issue 1's fix involves a product choice the task text doesn't settle: when the answer + provenance genuinely cannot fit in 4096, what should give — the provenance line, the provenance-and-then-tail-of-answer, or (as today) the whole answer line? Default recommendation: drop provenance first, never the marker. Fine to fold into 57-04.
