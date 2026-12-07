# Epic 57 — Architecture

The design is one decision applied everywhere: **the relay is the only author of
Telegram-visible text after creation.** It already holds the canonical body
(`payload_json`), the answer (`answer_json`), and the state — the clients were editing
from copies (or from nothing, which is how bodies died).

## §1 Who issues each Telegram edit

| Edit | Today | After this epic |
|---|---|---|
| create/send (ask, notify, push) | relay (POST /v1/messages) | unchanged |
| grouped reflect (AskUserQuestion highlight) | relay, webhook, body-preserving | unchanged (D8) |
| grouped finalize | relay, webhook | unchanged (D8) |
| **terminal answer edit** | **listener PATCH / router compose+edit — destroys or races** | **relay, webhook, eager (D3)** |
| sweep re-render (render_dirty) | relay, reaper, every 30 s | unchanged — demoted to failure net |
| expiry, cancel, escalation, nudge | relay, reaper | unchanged |
| PATCH-of-record (client text) | router, listener | still exists; no terminal-state callers after 57-05 |

## §2 The answered render (57-03)

`relay_server/render.py` is the one renderer. `render_body(payload, state)` strips or
appends the `#unanswered` tag. The answered-state compose is a **pure function of the
row**: `strip_tag(payload["text"])` + blank line + `✅ label` / `✍️ text` from
`answer_json` (clipped by the existing length guard) + optional italic `provenance`
from the payload. It is computed at render time and never stored — `payload["text"]`
keeps only what the chat showed at send time, so re-render is byte-idempotent
(state.md invariant 1). The natural seam is `render_body_row(row)`, which already has
state and payload; `answer_json` comes from the same row. Do **not** thread roles,
qids, or workspace knowledge into the relay — `provenance` is an opaque string chosen
by the sender (D2).

Send-time field: the message-create model accepts an optional `provenance` string
stored in the payload; the MCP `ask`/`notify` lib populates it (`Q-NNN · workspace`)
where a qid exists. Absent on old messages and old clients → renders without the line.

## §3 The eager terminal edit (57-04)

The webhook paths that call `_record_answer` (`_apply_text_answer` and the non-grouped
branch of `_handle_callback_query` — including the escalated-copy branches that answer
the **parent** row) gain, after a successful flip:

1. compute needs-edit = the row carried a keyboard **or** `render_dirty` was set
   (ack-notifications are `kind="notification"` → `awaits_human` false → never
   `render_dirty`, but they have a keyboard that must go);
2. render via §2 and issue one `backend.edit_message(text=…, keyboard=None)`;
3. on Telegram accept — including `is_not_modified`, which is the expected outcome of
   a race — clear `render_dirty`; on failure leave it set and let the sweep retry.

The answer itself is already durable before the edit (state flips in the same
transaction as today), so an edit failure never fails the tap; the toast
(`answer_callback_query`) is unchanged. `_cancel_escalated_children` keeps its existing
call site and ordering relative to the parent's edit.

The comment at `app.py:1521-1524` ("an eager render … was considered and rejected: …
Do not reintroduce it") is rewritten, not deleted: its rationale assumed a client PATCH
lands within a second of the flip, and 57-05 removes that PATCH. Leave the reasoning
and the reversal date in place so the next reader doesn't "fix" it back.

## §4 render_dirty lifecycle

Set: by `_record_answer`'s caller (`awaits_human`), by expiry/cancel flips.
Cleared: by PATCH-of-record (unchanged), by the sweep after its edit, and now by the
eager edit after accept. The sweep's 30 s cadence (`reaper_loop`, `reaper.py:1330`) is
untouched — after this epic a healthy path never waits for it.

## §5 The escalation banner (57-01) and marker (57-01/57-02)

`_escalation_pass` builds `body_text = render_body(payload_for(row), "open")`
(`reaper.py` ~1176) and sends it (~1243). The banner is prepended to `body_text`
**there and only there** — `render_body` is shared with nudges and edits and must stay
banner-free. The duration comes from the payload's `escalate_after_sec`, humanized.
The retried-send path (existing child with `tg_msg_id = 0`) rebuilds `body_text` and so
carries the banner naturally — pin it with a test anyway.

Answer provenance: the two parent-attribution branches (`_apply_text_answer` and the
callback handler's escalated branch) add `escalated: True` to the dict passed to
`_record_answer`; `_format_answer_rows` passes it through to the feed. The listener
suffixes its answer line from that flag (57-02). An old relay omits the field; an old
listener ignores it — both directions degrade to today.

## §6 Client retirement (57-05)

- **Listener** (`questions_listen_lib.py`): `_finalize`'s `edit_message` PATCH and
  `_finalize_text` are deleted (dead code rule). Watermarks, `_record_applied`, queue
  application, and late-answer *queue* recording all stay; the late chat note is gone
  (P0-6).
- **Router** (`telegram_permission_router.py`): `finalize_message` no longer composes
  `body + ✍️ answer` nor edits nor strips buttons for answered relay messages — the
  webhook already did, and a second author risks the double marker (a PATCH variant
  would persist the marker into `payload_json`, which the next render appends again).
  Trace `edit_message_text`'s transport and remove the whole dead path; keep any
  non-relay legacy use only if one genuinely exists.
- **MCP** (`questions-mcp/questions_mcp_lib.py`): populate the `provenance` payload
  field at send.

## §7 Races worth testing, not just reasoning about

| Race | Winner / resolution |
|---|---|
| eager edit vs listener PATCH (mixed versions) | last write wins; ends stubbed until listener updates — accepted (invariant 4) |
| eager edit vs sweep | `is_not_modified` tolerated both directions; flag cleared by whoever edits last-successfully |
| eager edit vs router compose (if 57-05 were skipped) | double marker — this is why 57-05 gates 57-06 |
| second tap on a terminal row | `_record_answer` returns False; toast "no longer active"; no edit |
| escalation send vs answer arriving mid-pass | existing behavior; the banner changes nothing about it |
