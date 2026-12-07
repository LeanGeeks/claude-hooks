# 57-04 — Relay: the eager terminal edit at tap time

**Status:** todo · **Depends on:** 57-03 · **Touches:** `relay-server/` only

Task 57's webhook half — the concurrency-flavoured one. **Read first:**

- [brd.md](./brd.md): D3, D7, D8; the degradation matrix in [state.md](./state.md)
  invariant 4.
- [architecture.md](./architecture.md): §1, §3, §4, §7 — all of it.
- `relay_server/app.py`: `_record_answer` (`:1493`) and its "do not reintroduce"
  comment (`:1521-1524`) — which this task **rewrites** (P0-3); `_apply_text_answer`
  (~`:2855`); `_handle_callback_query` (`:2915`) and its escalated branch; the
  PATCH-of-record handler (`:873-913`) for the race surface; `_is_not_modified`.
- `relay_server/reaper.py`: `_cleanup_sweep` (`:662`) — the net you must not break;
  `reaper_loop` (`:1330`).
- `relay_server/render.py`: 57-03's compose.

## Scope

1. **The eager edit** after a successful `_record_answer` flip, in every path that
   reaches it (typed reply and button tap, direct and parent-attributed — for the
   parent-attributed case the edit targets the **parent** row's message):
   - needs-edit predicate: the row carried a keyboard **or** `render_dirty` was set
     (ack-notifications: `kind="notification"` → never `render_dirty`, but their
     keyboard must go);
   - one `backend.edit_message(text=<57-03 render>, keyboard=None)`;
   - clear `render_dirty` only after Telegram accepts; `is_not_modified` counts as
     accepted (a race's expected outcome); on any other failure leave the flag for the
     sweep and log.
2. **Failure containment**: an edit failure never fails the webhook answer — the state
   flip is already durable. The `answer_callback_query` toast path is unchanged.
3. **The comment rewrite** at `app.py:1521-1524`: keep the reasoning, record the
   reversal (the client PATCH assumption died with 57-05; one edit per answer, same
   budget; date it) so nobody "fixes" it back.
4. **Tests** (FakeTelegramBackend):
   - a tap issues exactly one `editMessageText` with body + answer line and
     `keyboard=None`, within the webhook request;
   - an ack-notification (keyboard, never `render_dirty`) gets the edit;
   - a second tap on the terminal row: no edit, toast path;
   - a forced Telegram failure: flag stays set, the next sweep edits (the net);
   - `is_not_modified` on the eager edit clears the flag;
   - the parent-attributed tap edits the parent's chat message and still cancels the
     child copies in the existing order;
   - the grouped flow (reflect/finalize) is untouched (D8);
   - mixed-version: a PATCH-of-record landing after the eager edit does not crash
     anything (last-write-wins is accepted degradation).

## Constraints

- One Telegram edit per answer (invariant 3). No new routes, no schema change.
- The sweep's code is unchanged except where 57-03's render changed what it renders.
- Relay suite green, counts recorded. **No deploy.**

## Done when

- D3 holds: the ✅ and the button strip are observably relay-side and prompt (the test
  asserts the edit happens inside the webhook call, not after a sweep tick), and the
  sweep demonstrably covers a failed edit.
