# Review Report - 57-01 Relay: escalation banner + answer marker

## Verdict: PASS

No BLOCKER or HIGH issues. Three LOW notes, none blocking the commit. The diff is
small, correctly scoped, and every task-file bullet is implemented and pinned by a
test that exercises the real code paths.

## Completeness Check

Task file: `tasks/57_ack_destroys_notification_body/57-01-escalation-banner_sonnet.md`

| Requirement | Status | Evidence |
|---|---|---|
| Scope 1 — banner prepended to `body_text` in `_escalation_pass` before send, after `render_body`; one line + blank line + body | MET | `relay-server/relay_server/reaper.py:1241-1245` — `body_text = f"{escalation_banner(original_payload)}\n\n{body_text}"`, placed after the empty-body guard, before `send_message` (reaper.py:1300). `original_payload = payload_for(row)` hoisted above the guard (reaper.py:1232) — pure function, semantics unchanged |
| Scope 1 — wording + humanization per brd D4; elapsed from payload `escalate_after_sec`; outside `render_body` (P0-4) | MET | `reaper.py:294-333`: `_ESC_BANNER_TAIL` + `escalation_banner` produce exactly the D4 wording (verified by running it: `⏳ No answer in 24h — this is an escalated copy. The original is still live in its own chat; the first answer wins, and you can decide instead.`). `render.py` has zero diff (checked `git diff HEAD -- relay_server/render.py` → empty) |
| Scope 2 — humanize helper, small, tested, beside the reaper's text helpers | MET | `reaper.py:300-313` (`humanize_duration`), directly after `nudge_text` (reaper.py:266). Hours deliberately win over days: 86400 → `24h`, never `1d`/`86400`. Tests at `tests/test_escalation.py:231-245` |
| Scope 3 — `escalated: True` in both parent-attribution branches; parent answers never get it; `_format_answer_rows` passes it into the feed, absent for old rows/old relays | MET | Typed-reply branch `app.py:2890` (`{"text": text, "via": via, "escalated": True}`); button branch `app.py:3016,3025` (`escalated_answer = {**answer, "escalated": True}` — a copy, so the plain branch's `answer` dict at app.py:3003-3008/3055-3062 stays marker-free). Feed passthrough `app.py:1380-1384` — key added only when `answer.get("escalated")` is truthy, so old rows and parent-row answers serialize exactly as before (absent, not null) |
| Scope 4 — tests: child text = banner + body; parent renders and nudge banner-free | MET | `tests/test_escalation.py:278-311` (byte-exact slice: `sent.text[len(BANNER)+2:] == render_body(payload, "open")`), `:314-367` (nudge reply + parent expiry edit checked banner-free, plus stored payloads never banner-ized) |
| Scope 4 — duration humanized from `escalate_after_sec` | MET | `tests/test_escalation.py:231-245` unit; `:249-258` wording pins built from an independently constructed string (`_banner()`), not from the implementation — a genuine wording pin |
| Scope 4 — retried-send path (existing child, `tg_msg_id = 0`) carries banner | MET | `tests/test_escalation.py:376-414`: a `FirstFailBackend` exercises the real retry path (send raises → child left at `tg_msg_id=0`, `escalate_at` kept → second tick reuses and re-sends with banner). Verified the production path supports this: body_text is rebuilt from scratch each tick (reaper.py:1232-1245), so the banner cannot stack |
| Scope 4 — button tap + typed reply on child mark parent's `answer_json` and feed; direct parent answer does not | MET | `tests/test_escalation.py:422-515` (both go through the real webhook → `_handle_callback_query`/`_apply_text_answer` → `_record_answer`; exact-dict equality on `answer_json` at :507-511), `:518-556` (asserts `"escalated" not in answer` and `"escalated" not in feed_row` — key absence, byte-level) |
| Scope 4 — `cancel_escalated_children` losing-copy edit keeps the banner | MET | `tests/test_escalation.py:565-585` (exact text = `BANNER_24H + "\n\n" + render_body(payload, "cancelled")`, `keyboard=None`); plus the three strengthened assertions in `tests/test_cancel_cascade.py:98,162-166,367-371` — these keep exact-text equality (not weakened to substring), using `escalation_banner({})` because their `_add_child`-seeded payloads genuinely lack `escalate_after_sec` (test_cancel_cascade.py:54-55) |
| Scope 4 — D8 byte-identical pin for never-escalating messages | MET | `tests/test_escalation.py:593-632`: byte-exact send text, a full reaper tick with config (all passes) causes no edit and no re-send |
| Constraint — `render_body`, `nudge_text`, sweep untouched | MET | Diff touches none of them; `nudge_text` (reaper.py:266-286) read and matches; `_cleanup_sweep` (reaper.py:714) not in diff; escalation_banner appears at exactly two production sites (grep: reaper.py:447, reaper.py:1245) |
| Constraint — no schema change (P0-5) | MET | `db.py`, `models.py`: no diff. The only new field is the optional feed/answer_json key |
| Constraint — suite green, baseline + new count recorded | MET | 441 baseline + 16 new = 457 verified by collection arithmetic (`pytest --collect-only`: 457 total, 16 in test_escalation.py) and by actually running it: **457 passed** |
| Constraint — no deploy, no client-side edits | MET | Diff contains no `.claude/` or `questions-mcp/` content. The three `.claude/hooks/*.py` files with post-2026-12-06 mtimes are content-identical to HEAD (git status clean — mtimes come from the already-committed cache-probe work). The untracked `tasks/28_agent_runtime_telemetry/` dir is an old epic (file dates 2026-08-31), unrelated to this change |
| Done when — D4 relay half, D5 relay half, D8 holds | MET | All of the above |

State.md data-flow verified end to end: `escalate_after_sec` is stored at create
(`payload_json = body.model_dump_json()`, app.py:646; `escalate_at` is only computed
when the field is supplied, app.py:681-702, so every real escalating row carries it);
the child inherits the parent's raw payload (reaper.py:1267), so the cancel edit's
banner renders with the correct duration too; `escalation_banner` degrades to the
durationless form (`int(payload.get(...) or 0)` with TypeError/ValueError guard,
reaper.py:324-331) only for corrupt rows — unreachable in practice, covered by unit
tests. Marker flow: webhook → both escalated branches → `_record_answer` stores the
whole dict (`json.dumps(answer)`, app.py:1544) → feed query filters
`state='answered'` + installation (app.py:1256-1277, so cancelled children never
appear) → `_format_answer_rows` passthrough. Cross-task invariant 1 (no double
banner) holds structurally: the banner is derived at send/edit time and never
persisted; invariant 5 (banner stays on a cancelled copy) holds via the reaper.py:447
prepend and `render_dirty=0` on cancel (children never expire, so the sweep can never
strip it).

## Issues Found

### Issue 1: [severity: LOW]
- **File:** `tasks/57_ack_destroys_notification_body/state.md:15`
- **Problem:** The diff includes the task-table status flip (todo → in_progress),
  which is technically outside the task's "Touches: `relay-server/` only". This is
  the epic's own orchestration bookkeeping and matches the convention in recent
  history, so it is almost certainly intended — but the committer should know it is
  riding along in this commit.
- **Fix:** None needed if intentional; otherwise revert that one line before commit.

### Issue 2: [severity: LOW]
- **File:** `relay-server/.venv` (environment), surfaced at test time
- **Problem:** The rebuilt venv (python 3.14.4) emits a pytest-asyncio
  `asyncio_default_fixture_loop_scope unset` deprecation warning on every run. It is
  environment repair as reported, and nothing in product code depends on the venv
  improperly (`pyproject.toml`/`requirements.txt` have no diff); but the warning will
  nag every future suite run and will eventually become a behavior change when
  pytest-asyncio flips the default.
- **Fix:** (follow-up, not 57-01) add `asyncio_default_fixture_loop_scope = "function"`
  under `[tool.pytest.ini_options]` in `relay-server/pyproject.toml`.

### Issue 3: [severity: LOW]
- **File:** `relay-server/relay_server/app.py:3016`
- **Problem:** `escalated_answer = {**answer, "escalated": True}` is built before the
  parent-open check, so it is constructed-but-unused when the parent is missing or
  already terminal (the stale-copy cancel path). Purely cosmetic — one dict copy on a
  cold path — and building it at the top of the branch is a defensible style.
- **Fix:** None needed; optionally move construction inside the
  `parent is not None and parent["state"] == "open"` block.

## Code Quality Notes

- The `{**answer, "escalated": True}` copy (rather than mutating the shared `answer`
  dict) is the right call — it is what keeps the plain branch byte-identical, and the
  comment at app.py:3013-3015 explains why.
- `_format_answer_rows` writes the literal `True`, never echoing whatever the stored
  JSON carried, so the feed can never leak a garbage truthy value. Good.
- Banner constants and helpers sit beside `nudge_text` as the task asked, with
  docstrings that cite the decision (P0-4, hours-over-days rationale).
- Test quality is high: all 16 new tests exercise real code (FakeTelegramBackend,
  real webhook POSTs, real reaper ticks — no mocking of the unit under test), and the
  wording pins are built from an independently written string, so a wording regression
  in `escalation_banner` would fail them. The exact-slice assertion in
  `test_child_text_starts_with_banner_and_keeps_body` catches double-banner stacking;
  the retried-send test pins only the prefix, which is acceptable since the retry
  rebuilds the text from scratch (a stacking bug there is structurally impossible).
- Minor observation, not a gap for this task: if a grouped (AskUserQuestion) message
  were ever escalated, taps/replies on its copy take the grouped branches before
  parent attribution (app.py:2870-2873, 2987-3001) and would carry no marker. D8
  keeps the grouped flow unchanged and architecture §5 names exactly the two branches
  changed, so this is out of scope — worth remembering if grouped escalation ever
  becomes a real flow.
- `humanize_duration(0)` returns `"0h"` if called directly; unreachable via
  `escalation_banner` (guarded `seconds > 0`). Harmless.

## Test Run

- `cd relay-server && ./.venv/bin/python -m pytest tests -q` → **457 passed in 7.70s**
  (0 failed; only the pytest-asyncio loop-scope deprecation warning from the rebuilt
  venv). Baseline arithmetic verified independently: 457 collected − 16 collected in
  `tests/test_escalation.py` = 441, matching the implementer's recorded baseline.
- `python3 -m py_compile` on all four changed/new Python files: OK.
- Module import + smoke-run in the venv: OK; `escalation_banner({'escalate_after_sec':
  86400})` reproduces the brd D4 wording byte for byte.
- The three modified `test_cancel_cascade.py` assertions and the 16 new tests all
  pass individually (`pytest tests/test_escalation.py tests/test_cancel_cascade.py -v`:
  40 passed).

## Questions for User

None.
