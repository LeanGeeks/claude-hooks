# Epic 57 — State & orchestration

Read [brd.md](./brd.md) and [architecture.md](./architecture.md) first.

**Numbering.** This epic discharges two filed tasks: [56](../56_unmarked_escalation_copy.md)
(rows 57-01/57-02) and [57](../57_ack_destroys_notification_body.md) (rows 57-03..57-07).
They are bundled because both edit the relay's render paths and 57's doc requires they
land together, not interleaved half-applied. 58 is taken (retire-and-gc). The two filed
`.md` files stay as problem records; where they differ from this epic's brd, the brd wins.

## Tasks

| # | Task | Status | Depends on | Notes |
|---|------|--------|------------|-------|
| 57-01 | [Relay: escalation banner + answer marker](./57-01-escalation-banner_sonnet.md) | done | — | Task 56 relay half. `relay-server/` only. |
| 57-02 | [Client: escalated-answer provenance](./57-02-answer-provenance_sonnet.md) | done | 57-01 | Task 56 client half. Works against an old relay. |
| 57-03 | [Relay: the answered render composes](./57-03-answered-render_sonnet.md) | done | — | Task 57 render half. `render.py` + send-time field. |
| 57-04 | [Relay: eager terminal edit at tap time](./57-04-eager-terminal-edit_opus.md) | done | 57-03 | Task 57 webhook half. The concurrency-flavoured one. |
| 57-05 | [Clients stop authoring terminal text](./57-05-clients-stop-text-edits_sonnet.md) | done | 57-04 | Listener + router + MCP. Required with 57-04, not a follow-up. |
| 57-06 | [Deploy the relay, install on h02](./57-06-deploy-relay-h02.md) | done | 57-01..57-05 | **Orchestrator.** Relay redeploy needs operator consent (3 users). |
| 57-07 | [Listener rollout, other machines](./57-07-other-machines_human.md) | todo | 57-06 | **human** (operator). Release notes incl. amux-gc coupling. Awaiting operator rollout; material below. |
| 57-08 | [Relay: terminal feedback for the force-reply arm](./57-08-force-reply-confirmation_sonnet.md) | done | 57-04 | Follow-up defect (operator report 2026-12-07): no-buttons questions get no terminal feedback — Telegram refuses every edit of force-reply-sent messages. Confirmation reply instead. |

## Phase 0 — decisions locked before any task agent

Locked by the orchestrating session on 2026-12-07 with the operator ("all message edits
should be on the relay side"; "bundle it, make it a single epic"):

- **P0-1 — Compose, never replace.** Every terminal chat render derives from the
  canonical `payload_json` text plus row state (plus `answer_json` for answered rows).
  No path — client or relay — overwrites the body with a stub.
- **P0-2 — The `✅` line is derived, never persisted.** The answered-state render
  computes `marker + answer` fresh from `payload["text"]` + `answer_json` on every
  render and never writes it back into `payload["text"]`. The only writer of
  `payload["text"]` remains PATCH-of-record, and after 57-05 no client PATCHes terminal
  text at all.
- **P0-3 — The webhook owns the terminal edit, eagerly.** The answer tap performs the
  render + `editMessageText(text, keyboard=None)` inside the webhook request; one edit
  per answer, `render_dirty` cleared only after Telegram accepts (`is_not_modified`
  counts as accepted). The reaper sweep stays the failure net it was designed as. This
  reverses the "do not reintroduce" note at `app.py:1521-1524` — that note assumed a
  client PATCH within a second of the flip; 57-05 removes it. **Rewrite the comment,
  do not leave it contradicting the code.**
- **P0-4 — The banner is baked at escalation send.** `_escalation_pass` prepends the
  generic banner to the child's `body_text` before sending; `render_body` itself is not
  touched (nudges and edits share it). The relay learns no roles (23-02 invariant 4).
- **P0-5 — No schema change.** `answer_json`, `payload_json`, and the feed shape absorb
  everything; new fields are optional and absent-on-old-relay.
- **P0-6 — The late-answer note is queue-only.** Lateness is queue-side state the relay
  cannot know; the chat shows the ordinary answered render and the queue entry records
  the lateness. (Supersedes 57 rev 3's "late note appends".)
- **P0-7 — The withdraw tombstone is out of scope.** `questions_ops.withdrawn_text`
  still replaces; a body-preserving withdrawn render is a follow-up task, not an epic row.

## Cross-task invariants

1. **Byte-idempotent re-render.** Rendering any terminal row twice, or after any
   interleaving of eager edit / sweep / (retired) client edit, yields byte-identical
   text. No double `✅`, no double banner.
2. **One renderer.** All body text flows through `render.py`; the relay never learns
   roles or qids (an optional send-time `provenance` string excepted — it is opaque).
3. **One edit per answer.** brd §2.7 budget (~1 msg/s per chat) untouched; the eager
   edit replaces the listener's PATCH and the router's edit, it does not add to them.
4. **Degradation matrix holds** (57 doc "Deployment and ordering"): old listener + new
   relay ends stubbed until the listener updates; new listener + old relay keeps the
   body, drops the tag, shows no `✅`.
5. **56's "not changed" list holds**: same-chat escalation still suppressed (51-02),
   the child inherits no nudge ladder, the banner stays on a cancelled copy.

## Log

- **2026-12-07 — 57-01 done.** Relay suite 441 → 457 (+16 in `tests/test_escalation.py`).
  - Banner derived at send/edit time only (never into `payload_json`); `render_body`,
    `nudge_text`, sweep untouched; losing-copy cancel edit keeps the banner.
  - `escalated: True` in both parent-attribution branches; feed key absent for
    unmarked/old rows. Review PASS (3 LOW): 2 fixed (pytest-asyncio
    `asyncio_default_fixture_loop_scope` pinned in `pyproject.toml`; `escalated_answer`
    construction moved after the parent-open check), 1 is this log's own bookkeeping.
  - Env note: `relay-server/.venv` rebuilt (python 3.14 upgrade had removed 3.12);
    suite green on the rebuild.
  - Reports: `agents_output/57-01_{implementation,review,fix}_report.md`.
  - Committed as `0be464b` (9 files, +995/−21, with the three reports).
- **2026-12-07 — 57-02 done.** Listener module 185 → 195 (+10); full hooks suite 3636 OK
  (4 pre-existing environmental skips). Effective against an old relay (marker key
  absent → today's behavior).
  - Queue line: `**Answered by:** @hpl (answered by Product lead) · …` — the existing
    label kept (task/brd's `**Answer:**` was the problem record's shorthand; renaming
    would break the byte-identical-unmarked requirement), suffix matches 15-05 §3
    byte-for-byte; chat finalize stays unannotated per 15-05's chat/record split.
    Marker carried through pending retries, sidecar, and `answer_row` reconcile;
    `PendingApply.escalated` serializes only when True (old index files parse).
  - Review PASS (2 LOW): exact-line pins tightened in the fix pass; **accepted LOW** —
    unconditional `existing.escalated` overwrite on pending refresh mirrors the adjacent
    `option_idx` pattern, reachable only via a relay downgrade mid-flight. Not fixed.
  - Reports: `agents_output/57-02_{implementation,review,fix}_report.md`.
  - Committed as `f90f221` (6 files, +507/−17, with the three reports).
- **2026-12-07 — 57-03 done.** Relay suite 457 → 482 (+16 answered-render tests, +9 clip
  give-up/hardening tests).
  - `render_body` gained keyword-only `answer`; the compose is a pure function of the row
    (`strip_tag(body)` + blank + `✅ label`/`✍️ text` + optional italic provenance,
    clipped per brd §2.6). Nothing writes `payload["text"]`; byte-idempotent. Send-time
    `provenance` is optional on the create model, stored in `payload_json` (no schema
    change). Sweep is the only new consumer: SELECT gains `answer_json`, render via
    `render_body_row`. Grouped finalize consolidated onto the shared renderer — review
    diffed old `_answer_line` against the compose over 12 shapes: byte-identical (D8).
  - Review 1 PASS + MEDIUM: escaped-inflation clip hole could silently drop the marker
    (all-`&` answer ≥819 chars, provenance ≳4085). Fixed with the locked give-up order —
    marker never drops, provenance drops whole, answer hard-clips last (floored positive).
    Review 2 PASS, probes reproduced; its LOW (detector misfire on a stub-shaped near-cap
    body — plausible for legacy stub rows) hardened with the `_safe_cut is not None`
    conjunct. **Accepted observations (review 2):** a no-safe-cut near-cap body now fails
    its edit loudly instead of silently dropping (answer safe in `answer_json`); tier 3
    sizes against the untrimmed body (matches the locked order's letter). Unreachable-LOW
    (empty-string `answer_json` divergence) recorded, not fixed.
  - Reports: `agents_output/57-03_{implementation,review,fix,review_2,fix_2}_report*.md`.
  - Committed as `2826aa4` (14 files, +1159/−48, with the reports and the 57-01/57-02
    commit reports).
- **2026-12-07 — 57-04 done (opus).** Relay suite 482 → 492 (+10 in
  `tests/test_eager_terminal_edit.py`; three reaper tests + one render test reworked to
  the new flow).
  - `_eager_terminal_edit(conn, backend, message_id)` re-reads the answered row (enforces
    read-after-write by construction), wired at all four `_record_answer` flip sites;
    parent-attributed branches edit the parent's message; eager edit →
    `_cancel_escalated_children` → toast, order pinned. `render_dirty` cleared only on
    accept incl. `is_not_modified`; ack-notifications skip the pointless flag write.
    Failure containment verified against the backend's raise-based contract. The
    app.py "do not reintroduce" comment rewritten per P0-3 (old reasoning kept, reversal
    dated 2026-12-07). reaper.py/render.py diffs empty.
  - Review PASS (3 LOW): docstring qualified for keyboard-only acks (fixed); **accepted** —
    force_reply rows now make two doomed edit calls vs one (spec-compliant per §3's
    letter, rate-safe); **accepted** — flip/re-read PATCH interleaving covered indirectly,
    no direct mid-request injection test.
  - Review handoff to 57-05: reaper.py sweep docstring (~:732-735, "the hook's PATCH
    lands within a second") goes stale once 57-05 lands — fold a comment-only touch into
    57-05.
  - Reports: `agents_output/57-04_{implementation,review,fix}_report.md`.
  - Committed as `02dec42` (9 files; with the reports and the 57-03 commit report).
- **2026-12-07 — 57-05 done.** Hooks suite 3617 OK (4 pre-existing environmental skips;
  net −19: retired deleted-behavior tests, terminal-answer parse tier removed with the
  parser, +5 MCP provenance). Relay suite 492 (docstring + client-kwarg only).
  - Listener: `_finalize`/`_finalize_text`/budget deleted; watermarks, `_record_applied`,
    queue application, `outcome="late"` queue recording all stay; late CHAT note gone (P0-6).
  - Router: `finalize_message`/`edit_message_text` deleted — **no legacy use existed**
    (only production caller was `finalize_message`); the three permission-hook callers
    keyboard-strip only. With them: `parse_terminal_answers` + constants, `_ChildRecord.body`.
  - MCP: `provenance = f"{qid} · {ws_id}"` on both send attempts; acks/notifications send
    none. `relay_server/client.py` gained the optional kwarg (the one relay code touch,
    needed for transport; old servers ignore the key).
  - D6 grep-clean: the only remaining client `.edit_message(` is the withdraw path (P0-7
    out of scope). Review verified the double-marker race is structurally closed (relay
    cancel flips only open rows; `already_closed` after the eager edit).
  - Review PASS (2 LOW stale comments, fixed). **For 57-07 release notes:** agent decisions
    and losing groups show the intact body, keyboard stripped, no marker on the new relay —
    by D6 design (no `answer_json` exists relay-side for those); and on an old relay a
    missing ✅ means "relay not updated yet", never "answer lost".
  - Reports: `agents_output/57-05_{implementation,review,fix}_report.md`.
  - Committed as `3328dc8` (21 files). All five engineering tasks landed; 57-06 awaits
    operator consent for the live redeploy.
- **2026-12-07 — 57-06 done (orchestrator-run, operator consent via AskUserQuestion:
  "Yes, deploy now").**
  - Pushed `b0e2956..3328dc8` (the five epic commits + the epic docs commit) to origin.
  - Relay redeployed on h02 (local — the orchestrating session IS on h02): image
    `29b66bf…` → rebuilt, container healthy, `/health` 200. DB unchanged: `user_version 0`,
    10 187 messages (P0-5 held — no schema change). Post-deploy sweep clean:
    `render_dirty` backlog 0, no due escalations, no errors in logs.
  - `./install.sh --yes` replayed; installed listener/router byte-match the repo; retired
    paths absent from the installed copy. Listener restarted 14:36:30 CET, active.
    **Task 58's `claude-amux-gc.timer` landed with the install, on by default**
    (next run 00:31 CET; opt-out `./install.sh disable amux-gc`) — for 57-07's notes.
  - **Live verification (operator-in-the-loop, real Telegram, hyppie-flow via `htl`):**
    - *Typed reply* — #10263 / Q-681: answered `13:41:21Z` by reply; body intact,
      `✍️ Can't tell before I answer`, provenance `Q-681 · hyppie-flow`, `render_dirty=0`
      (eager edit accepted inside the webhook POST, 200). Queue: Q-681 `[resolved]`.
    - *Button tap* — #10265 / Q-682: answered `13:45:54Z` via button; body intact,
      `✅ 1. Tapped`, provenance line, `render_dirty=0`. Listener applied Q-682 at
      `13:46:05Z` (long-poll wake, ~10 s, queue commit).
    - *Acked alarm* — #10266: answered `13:45:56Z`; alarm text fully readable,
      `✅ Acknowledge` marker-only (no provenance on notify — D2), `render_dirty=0`.
  - Mixed-version window is now **old listeners only**: machines still on the old
    listener stub their messages against this relay until they run 57-07.
  - Optional leftover offered to the operator: a stale #10092-class alarm as final
    proof (not exercised; the three live checks above cover D1/D2/D3).
  - Committed as `87ac67f`, pushed.
- **2026-12-07 — 57-07 handed to the operator.** Per-machine procedure is the task
  file's (`git pull` → `./install.sh --yes` → `systemctl --user restart
  claude-questions-listen.service`). Release notes to send with it (assembled from the
  57-05/57-06 reports):
  1. Terminal edits are relay-side and immediate: ✅/✍️ + button strip land at tap
     time; the sweep is only a failure net. Until a machine updates, its old listener
     still stubs — a missing ✅ there means "not updated yet", never "answer lost".
  2. The install also brings task 58's `claude-amux-gc` timer, on by default;
     `./install.sh disable amux-gc` opts out. (Landed on h02 2026-12-07, next run
     00:31 CET.)
  3. Escalated copies now carry a banner ("⏳ No answer in 24h — this is an escalated
     copy…"); answers on them record as operator decisions
     (`**Answered by:** @role (answered by <title>) · …`).
  4. Agent decisions and losing groups in the blocking flow now show the intact body
     with the keyboard stripped and no marker — by design (the webhook owns markers
     where an answer exists relay-side).
  Done-when per task file: every listener machine reports the new version live (an
  answered test message per machine shows body + marker within seconds).
- **2026-12-07 — 57-08 cut and done** (follow-up defect, operator report: force-reply
  arm has no terminal feedback — relay 10124/Q-669 evidence; the 57-04 review's
  accepted-LOW had seen the doomed calls but not the missing-feedback consequence).
  Relay suite 492 → 499 (+6 new, 1 reworked pin of the removed doomed behavior).
  - Answered no-buttons questions (the force_reply class — `render.is_force_reply_row`
    mirrors the send-time markup decision) now get the 57-03 compose as a confirmation
    REPLY (send_reply quoting the original) instead of an edit Telegram always refuses.
    One shared id-guarded `send_answered_confirmation` serves the eager path and the
    sweep; `confirmed_reply_msg_id` recorded in the payload accept-then-record (the
    only reachable partial state is settled); a pre-send DB re-read inside the helper
    closes the stale-snapshot double-send window (review fix, falsified).
  - **Invariant 3's letter is now "one editMessageText or one confirmation send" per
    answer** — the budget's spirit (one terminal Telegram write per answer) unchanged.
    Documented in `_record_answer`'s history comment and the helper docstrings.
  - **Accepted trade (review):** the sweep clears the flag even when its own send
    fails (its existing best-effort posture; feedback lost only on a double transient
    failure). Residual documented hole: process death in the one statement between
    send-accept and id-record can double-send once — same at-least-once class as the
    relay's other sends.
  - **Backfill (orchestrator's deploy-time one-off):** 10124's manual confirmation is
    telegram msg 11974 — record `confirmed_reply_msg_id=11974` and clear the flag; 8826
    (2026-11-15) optional.
  - Reports: `agents_output/57-08_{implementation,review,fix}_report.md`.
  - Committed as `5443f01`, pushed.
  - **Deployed 2026-12-08 (operator consent: "Yes, redeploy now" + "10124 only"
    backfill).** Redeploy healthy, sweep clean; 10124's payload carries
    `confirmed_reply_msg_id=11974`. **Live check (operator-in-the-loop): #10289/Q-683,
    a no-buttons force-reply question answered by text reply** — the relay sent exactly
    one confirmation reply quoting the original (body + `✍️` + provenance
    `Q-683 · hyppie-flow`), inside the webhook request (200), `render_dirty=0`,
    `confirmed_reply_msg_id=12047` recorded. Original bubble keeps its `#unanswered`
    tag — permanent platform limit on that arm; the confirmation reply is the feedback.
- **2026-12-08 — 57-07 release notes updated** (item 5, for the rollout message):
  force-reply questions (no buttons) now get a confirmation reply instead of a silent
  no-op — expect a new bubble quoting the question with the ✍️ answer; the original
  bubble's `#unanswered` tag stays (Telegram forbids editing those messages).
