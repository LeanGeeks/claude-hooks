# Review Report - 57-04 Relay: eager terminal edit at tap time

## Verdict: PASS

Implementation matches the task file, architecture §3/§4/§7, and P0-3. All four flip
sites wired, invariant 3 holds on every path, the flag lifecycle is exactly §4, failure
containment is layered and real (verified against the backend's actual raise-based
contract, not just the report's claim). reaper.py and render.py diffs verified empty.
Suite: 492 passed (baseline 482 + the 10 new tests — arithmetic checks out). No BLOCKER
or HIGH issues; three LOW observations, none requiring a re-spin.

## Completeness Check

**Scope 1 — the eager edit in every path: MET**
- Helper `_eager_terminal_edit` at `relay-server/relay_server/app.py:1571-1667`.
- All four call sites present and pass the right id:
  - `_apply_text_answer` escalated-parent branch: `app.py:2992`, `int(parent["id"])` — parent-attributed ✓
  - `_apply_text_answer` direct: `app.py:3019`, `int(row["id"])` ✓
  - `_handle_callback_query` escalated-parent branch: `app.py:3132`, `int(parent["id"])` ✓
  - `_handle_callback_query` direct: `app.py:3169`, `parsed.message_id` (== `row["id"]`; the row was loaded by that id at `app.py:3043`) ✓
- Grep confirms exactly four `_record_answer` call sites, all wired; none missed.

**(A) The re-read pattern: SOUND**
- (a) `_record_answer` writes `state='answered'` + `answer_json` + `render_dirty` in one
  UPDATE inside `with conn:` (`app.py:1547-1561`) — committed before it returns True.
  The re-read `_load_open_message_any` (`app.py:1607`, def `:1670-1680`) runs `SELECT *
  FROM messages WHERE id = ?` on the same connection — no state filter, so it sees the
  answered row; sequential awaits on one connection, so read-after-write ordering holds
  by construction. `render_body_row` then composes from the row's own `answer_json`.
- (b) TOCTOU: a concurrent PATCH-of-record between flip and re-read commits new payload
  text and `render_dirty=0`; the re-read sees exactly that, and the outcome (no edit if
  keyboard-less, or newest-body + answer line if keyboard) is §7 row 1's accepted
  last-write-wins. A concurrent sweep edit makes the eager edit land `is_not_modified`,
  handled as accepted (§7 row 2). Second tap: `_record_answer` returns False on the
  `WHERE ... state='open'` guard → no edit (§7 row 4). Nothing can re-set
  `render_dirty` on an already-answered row (all setters flip `state='open'` rows
  only), so the unconditional clear (`app.py:1653-1657`) cannot stomp a newer flag.
- (c) verified above — parent id on both parent-attributed branches.
- (d) Containment verified against the real contract: `HttpTelegramBackend.edit_message`
  (`telegram_backend.py:509-539`) raises `TelegramApiError` (incl. transport failures,
  `:414-429`) or `TelegramForbidden` (`:431-436`); it never returns a failure value, so
  "no exception ⇒ accepted" is sound. The helper catches `TelegramApiError`
  (`app.py:1628-1639`, `is_not_modified` falls through to the clear) and bare
  `Exception` (`:1640-1647`, covers `TelegramForbidden`), logging and returning in both.
  The render itself is raise-free in practice (`render.py`: `payload_for`/`_row_answer`
  swallow corrupt JSON; the over-cap "loud fail" path from 57-03 returns text Telegram
  rejects — which surfaces at the guarded `edit_message` call). The webhook route's
  catch-all (`app.py:1345-1351`) returns 200 even if something ever escaped. The toast
  is unchanged and follows the helper.

**(B) One edit per answer (invariant 3): HOLDS**
- Each path issues exactly one edit on the answered row. `_cancel_escalated_children`
  (`reaper.py:382-483`, empty diff) edits only child rows (`parent_message_id = ?`),
  never the parent; the toast is `answer_callback_query`, not an edit. Grouped flow
  untouched: `_handle_grouped_button` / `_handle_grouped_reply` /
  `_finalize_group_if_complete` (`app.py:2860-2951`, `:1971-2050`) have no diff hunks
  and no eager edit — they use `_record_provisional` and their own per-member finalize
  edits (D8).

**(C) Flag lifecycle (§4): CORRECT**
- Clear only on accept incl. `is_not_modified` (`app.py:1628-1639` falls through to
  `:1649-1667`); failure leaves it set + logged (`:1630-1636`, `:1641-1646`).
- Ack-notification (keyboard, never flagged): the edit fires via the keyboard arm
  (`:1610-1612`) and the `if not dirty: return` (`:1649-1651`) skips the pointless
  flag write.
- Empty-body guard (`:1614-1619`) leaves the flag; the sweep DOES clear it:
  `_cleanup_sweep` selects `state != 'open' AND render_dirty = 1` (`reaper.py:738-745`),
  skips the edit on empty render (`:760-762`), then clears the flag **regardless of the
  edit's outcome** (`:788-799`, "cleared regardless of the edit's outcome" comment).
  No stuck flag.

**(D) Comment rewrite (P0-3): MET**
- `app.py:1528-1539`: old reasoning preserved (hottest path, brd §2.7 ~1 msg/s budget,
  dated 2026-08-16), reversal recorded with the correct rationale (the client-PATCH
  assumption died with 57-05; eager edit is the mechanism, sweep the net; one edit per
  answer, same budget — state.md invariant 3), dated 2026-12-07, "Do not remove it
  again." Grep confirms no "do not reintroduce" text remains anywhere. The rewritten
  first paragraph (`:1514-1521`) accurately describes the new caller-performs-edit flow
  and does not contradict the code.

**(E) Reworked tests — NOT weakened; strengthened**
- `test_reaper.py` `test_record_answer_hole_button_tap_is_swept` (`:1257`): old pinned
  "flip reaches Telegram not at all"; new pins the eager edit's exact compose,
  `keyboard=None`, TAG-free, flag already 0, AND `assert _edits(ctx.backend) == edits`
  after the tick — the sweep re-edited nothing (strict list equality, stronger than the
  old count). The sweep's remaining job (nudge delete, flag stays 0) still asserted.
- `test_reaper.py` `test_record_answer_hole_plain_text_reply_is_swept` (`:1297`): now
  pins the force_reply/uneditable class end to end: eager attempt recorded and refused
  (the fake records the call before raising, `telegram_backend.py:286-298`), flag
  stays 1, sweep retries the byte-identical compose (`edits[1].text == edits[0].text`),
  flag cleared. Real new-flow behavior, not a relaxation.
- `test_reaper.py` `test_patch_after_the_flip_costs_the_sweep_no_telegram_call`
  (`:1339`): now flip → eager edit → PATCH → tick with zero Telegram calls asserted
  (`:1364-1368`); the no-sweep-cost property survives intact.
- `test_render_answered.py` `test_sweep_edits_answered_row_to_body_plus_answer_line`
  (`:375`): the tap's eager edit pins the compose byte-exactly incl. provenance
  (`:426-429`); a tick adds nothing; the sweep's byte-identical compose is pinned by
  forcing `render_dirty = 1` back on via direct SQL (`:445-448`) — that is precisely
  the DB state a failed eager edit leaves (reached end-to-end, without forcing, by
  `test_failed_eager_edit_leaves_flag_and_next_sweep_edits`), and the production sweep
  consumes it through its unchanged SELECT. Legitimate forcing, not a backdoor: the
  sweep does exactly what it would do in production for that state.
- Both files' docstring changes are accurate.

**(F) Ordering: PINNED**
- All four sites: eager edit → `_cancel_escalated_children` → (callback paths) toast.
  `test_parent_attributed_tap_edits_parent_then_cancels_children`
  (`test_eager_terminal_edit.py:479-583`) asserts `order.index(parent_tg) <
  order.index(child_tg)` (`:566-567`). `_cancel_escalated_children` behavior unchanged
  (reaper.py empty diff; code read — children only, banner kept, skips tg id 0).

**(G) D8 / scope: CLEAN**
- `git diff HEAD -- reaper.py render.py` → empty (verified explicitly, exit 0).
- No new routes (no `@app` hunks), no schema change, no client-side files.
- PATCH-of-record handler (`app.py:851-925`) — no diff hunk; the mixed-version test
  exercises it over HTTP, does not modify it.

**Task's eight test bullets: ALL PINNED** in `tests/test_eager_terminal_edit.py`
(10 tests; the eight bullets + typed-reply + negative-predicate neighbors):
1. one edit in-webhook, compose + `keyboard=None` (`:165-212`) — no reaper ran, so the
   edit can only have come from the webhook request; flag cleared; toast pinned.
2. ack-notification keyboard-only gets the edit, never flagged (`:263-301`).
3. second tap: still 1 edit, toasts `["Answered: Yes", "Already answered"]` (`:346-386`).
4. forced failure: webhook 200, flag stays 1, no edit recorded, next sweep ships the
   compose and clears (`:393-433`).
5. `is_not_modified` on the eager edit clears the flag; a tick makes zero calls
   (`:437-472`).
6. parent-attributed tap: parent edited (no banner), child cancelled with banner,
   index-order pinned (`:479-583`).
7. grouped reflect keeps keyboard+TAG, finalize gets `keyboard=None` compose; the
   reflect tap produced exactly one edit — no eager edit in between (`:590-655`).
8. mixed-version PATCH after the eager edit: 200, stub is canonical, flag stays clear,
   a tick makes zero calls (`:662-715`).

Could any pass against a broken implementation? Checked the failure matrices against
plausible breakages: clear-on-failure → caught by test 4; treat-not-modified-as-failure
→ caught by test 5; edit-with-tag / wrong compose → caught by exact-text + TAG
assertions; child-edited-instead-of-parent → caught by test 6; eager edit on grouped
provisional taps → caught by test 7's count; re-edit on second tap → caught by test 3.

## Issues Found

### Issue 1: [severity: LOW]
- **File:** relay-server/relay_server/app.py:1600-1605 (docstring), reaper.py:738-745
- **Problem:** The helper docstring's failure paragraph reads "``render_dirty`` stays
  set for the reaper's cleanup sweep to retry" unconditionally, but for the
  keyboard-only arm (ack-notifications, `dirty=False`) there is no flag: on a rejected
  eager edit nothing is left for the sweep, whose SELECT is `render_dirty = 1 OR
  nudge_tg_message_id IS NOT NULL` — the keyboard simply persists with no retry. This
  is not a regression (pre-57-04 that class got no terminal edit at all) and is within
  §4's flag design; the code itself is self-aware (`app.py:1649-1651` "had no flag to
  clear").
- **Fix:** One qualifying clause in the docstring's failure paragraph ("when the flag
  was set — an ack-notification has none"), or leave as-is and fold into 57-05's
  doc pass.

### Issue 2: [severity: LOW]
- **File:** relay-server/relay_server/app.py:1621-1647
- **Problem:** For the force_reply class (button-less `reply_required` questions,
  always `render_dirty=1`), Telegram refuses every edit permanently
  (`is_not_editable`). The eager edit is therefore guaranteed-futile, and per §3's
  letter (only `is_not_modified` counts as accepted) the flag is left for a sweep
  retry that is equally futile — two doomed Telegram calls where pre-57-04 had one.
  Spec-compliant and rate-safe (invariant 3's ~1 msg/s budget untouched), but a
  known-doomed retry.
- **Fix:** None required now. If ever revisited: treat `is_not_editable` on a
  text-edit as terminal (clear the flag) — but that contradicts architecture §3 as
  written, so it would need a spec note first. Fine to leave.

### Issue 3: [severity: LOW]
- **File:** relay-server/tests/test_eager_terminal_edit.py:662-715
- **Problem:** The mixed-version test PATCHes after the eager edit completes; the
  §7 interleaving where the PATCH commits *between* the flip and the helper's re-read
  is not directly exercised (would require injecting a PATCH mid-request). The
  decision logic for that window (re-read sees PATCH's payload + cleared flag) is
  covered indirectly by the helper's structure and the predicate tests, so this is a
  coverage nit, not a correctness gap.
- **Fix:** None required; a comment noting the un-exercised interleaving would do.

## Code Quality Notes

- The re-read-in-helper shape is the right call here: it makes the read-after-write
  ordering structural (no caller can pass a stale pre-flip row), keeps all four call
  sites one-liners, and concentrates the predicate + containment in one reviewed place.
- The predicate deliberately mirrors the sweep's semantics (render_dirty-or-keyboard,
  empty-body skip), with the one documented divergence (keyboard-only rows have no
  net) inherent to §4's flag design.
- `RejectedFirstEditBackend` latches on the first `edit_message` globally; currently
  safe (create uses `send_message`), but a tap-index-targeted variant would be more
  robust if these tests grow.
- reaper.py's `_cleanup_sweep` docstring (`reaper.py:732-735`) still says "the hook's
  PATCH (or a cancel) lands within a second of the flip" — accurate for today
  (PATCH-of-record exists until 57-05) but will go stale after 57-05; D8 rightly kept
  reaper.py untouched here. Worth a line in 57-05's scope.
- The parent-attributed call sites carry a short P0-3 rationale comment; good.

## Test Run

- Byte-compile: `./.venv/bin/python -m py_compile` on app.py, reaper.py, render.py,
  and all three test files → OK.
- Import: `import relay_server.app / reaper / render` → OK (Python 3.14.4).
- Full suite: `cd relay-server && ./.venv/bin/python -m pytest tests -q` →
  **492 passed in 8.03s**, exit 0, no skips (matches the reported 482 → 492; +10 =
  the ten tests in `test_eager_terminal_edit.py`).
- Empty-diff claim: `git diff HEAD -- relay_server/reaper.py relay_server/render.py`
  → empty output, exit 0.

## Questions for User

None.
