# Architecture

This repository wires **Claude Code** to **Telegram** so that permission
prompts, questions, and idle notifications can be handled from a phone. It has
two cooperating halves:

1. **Client-side hooks** (`.claude/hooks/`) — per-invocation Python scripts that
   Claude Code runs on hook events. They talk HTTP to the relay.
2. **The relay server** (`relay-server/`) — a central HTTPS service that owns the
   Telegram bot token, receives Telegram callbacks via webhook, and routes
   answers back to whichever installation is waiting.

A separate, unrelated subsystem (`ai-notification-extension/`) is a legacy
GNOME notification experiment and is **not** part of the Telegram flow.

---

## Why a central relay (not a per-device bot poller)

Telegram allows only one consumer of `getUpdates` per bot token, so multiple
machines polling the same bot raced — a button tap could land on the wrong
device. The relay fixes this: the **server** owns the token and uses a
**webhook**, and each device authenticates with its own **installation token**.
Answers are routed back to the exact installation that created the message.
The old per-device `telegram_daemon.py` poller has been **deleted**; there is no
long-running client-side daemon anymore. Each hook invocation long-polls the
relay HTTP API itself.

---

## Repository layout

```
.claude/
  hooks/
    pretool_hook.py              PreToolUse(Bash): allow/ask/deny against allowlist
    bash_command_parser.py       compound-command splitter (|, &&, ||, ;, …)
    settings_loader.py           reads permissions.allow/deny from settings.json
                                 (at the settings root: project_key.resolve_settings_root)
    permission_request_hook.py   PermissionRequest: send to relay, long-poll, decide
    telegram_permission_router.py relay transport + message formatting + answer→decision
    permission_state_store.py    local JSON state store; cross-hook race coordination
    posttool_hook.py             PostToolUse: cancel relay msg when terminal resolved
    notification_hook.py         Notification(idle_prompt): forward last msg to Telegram
    roles_config.py              role catalog + binding loader; roles_report, format_roles_table
    questions_store.py           queue-file engine: anchor resolution, id allocation, compose, apply_answer, withdraw, claims ledger (pure: no subprocess)
    questions_git.py             the only module that runs git: claims an id on the upstream, commits/pushes queue files (opt-in, [questions] sync)
    questions_ops.py             withdraw / claim / sync — shared by the MCP server and claude-questions
    questions_listen_lib.py      index + listener runtime: poll loop, watermark, pending retry, git-sync retry
    epic_driver_lib.py           epic driver (epic 50): all tick logic — ledger, schedule, checks, state, events, session policy, reconcile, alarms, tmux; effects behind one `World`
    cache_probe_lib.py           cache-probe engine: transcript `api-request` records → request pairs (idle vs cache read); headless probe runs, their worker and reports (see docs/cache-probe.md)
  bin/
    questions-listen             listener process lifecycle (systemd ExecStart); logic lives in questions_listen_lib.py
    epic-driver                  epic driver CLI (validate, enable, disable, pause, resume, status, tick, mark, queue); argparse, path setup and the stamp check, then epic_driver_lib (see docs/epic-driver.md)
    cache-probe                  cache-probe CLI (transcripts, run, status, report, wait, stop, resume, clean); every verb is cache_probe_lib (see docs/cache-probe.md)
  settings.json                  permissions allow/deny (+ statusline); hooks merged in by installer
questions-mcp/
  server.py                      questions MCP server: ask, notify, withdraw, claim (uv --script, registered user-scoped)
  questions_mcp_lib.py           ask/notify logic: role resolution, write-then-send, index write; withdraw/claim delegate to questions_ops
install.sh                       interactive installer — selects features, merges permissions, wires hooks (see docs/installer.md)
shell/
  profiles.example.toml          shipped template for ~/.claude/profiles.toml
  amux-spawn.bash                shell integration: auto-generates aliases from profiles
  amux-spawn-completion.bash     bash completion for amux-spawn + profile names
  claude-roles                   diagnostic: per-role destination + errors (claude-roles --help)
  claude-questions               queue state, listener state, --check, --check-contract, --reindex; --withdraw, --claim, --sync
docs/
  roles.example.toml             copy-paste template for .claude/roles.toml
  roles-prompt-example.md        agent-facing prose to adapt into CLAUDE.md
  questions.example.toml         copy-paste template for [questions] in .claude/roles.toml
  questions-prompt-example.md    agent-facing prose for async ask (when/body/options/citing id)
  async-questions.md             operator guide: config, listener, diagnostics, "answer didn't arrive" walkthrough
  questions-contract.md          adopter-facing statement of the six parse-contract rules + --check-contract
  epic-driver.md                 epic-author and operator guide for the epic driver: ledger, approvals, on/off, attaching, status, alarms, the silent-stall gap
  cache-probe.md                 operator guide for the cache probe: how a prompt-cache lifetime is measured, the two ways to ask, and what was measured for z.ai
  prompts/epic-driver-driver.md  role prompt of the epic driver's driver session (installed under ~/.claude/epic-driver/prompts/)
  prompts/epic-driver-worker.md  role prompt wrapper for the driver's implementer and reviewer sessions
relay-server/
  relay_server/
    app.py                       FastAPI app: HTTP API + Telegram webhook + update dispatch
    client.py                    synchronous RelayClient used by the hooks
    telegram_backend.py          Bot API calls (HTML parse mode); Fake backend for tests
    models.py                    Pydantic request/response models; MessageKind/State literals
    db.py                        SQLite (WAL) schema + connection helpers
    waiters.py                   in-process long-poll waiter registry, keyed by message_id
    reaper.py                    background task: expire stale messages, cleanup sweep, nudge pass, purge idem keys
    render.py                    render_body + awaits_human: the single render function every send and edit uses
    availability.py              pure active-time arithmetic: parse_tz, parse_windows, is_active, advance_active
    binding_codes.py             BIND-XXXX-XXXX code generation/validation
    callback_data.py             pack (message_id, option_idx) into Telegram's 64-byte cap
    tokens.py                    installation token generation + hashing
    config.py                    server config (TOML + env precedence)
    client_cli.py / admin_cli.py relay-client / relay-admin CLIs
tasks/                           design/spec docs, one per feature increment
tests/                           unit + integration tests (run_all_tests.py)
```

---

## Configuration & identity

- **Client config:** `~/.config/claude-tg-relay/config.toml` with `server_url`
  and `installation_token`. Loaded by `RelayClient.from_config()`.
- **Server config:** `/etc/relay/config.toml` (or `RELAY_CONFIG`), keys
  `bot_token`, `webhook_secret`, `public_url`, `db_path`, … (env vars win).
- **Installation = device.** Each machine has its own installation token. Many
  installations can bind to the **same Telegram chat** (the user does this to run
  several machines from one chat).
- **Binding/pairing:** `relay-client bind` calls `POST /v1/bindings/request`,
  which returns a `BIND-XXXX-XXXX` code. The user sends that code to the bot; the
  webhook handler attaches the chat to the installation. Thereafter the relay
  knows `installation ↔ telegram_chat_id ↔ bound_user_id`.

---

## Client-side hook events

Hooks are wired into the **global** `~/.claude/settings.json` by
`install.sh` (never in project settings, to avoid double-firing):

| Event | Matcher | Script | Role |
|-------|---------|--------|------|
| `PreToolUse` | `Bash` | `pretool_hook.py` | Split compound command, check each sub-command against `permissions.allow/deny`. Four outcomes: `deny` for a deny match (unconditional, in every mode); `allow` when every sub-command is on the allowlist; `ask` for a **risk gate** — a `permissions.ask` match or a write redirect escaping the allowed write roots (payload `cwd`, `/tmp`, the project root, user-level `additionalDirectories`, and in `auto` / `bypassPermissions` / `dontAsk` the session's own auto-memory directory — see *Write roots* below; the write-safe `/dev` sinks excepted) or hitting a protected path (`<root>/.claude/settings*.json`, `<root>/.claude/hooks/`, `~/.claude/` outside the own memory dir), including an unresolvable target whose literal anchor lies outside or is protected, or that carries a literal `..` — which prompts in every mode; and **no output** for the **unknown** case — a command not on the allowlist, or a write target the gate cannot resolve and that names no escape (`> "$f.out"`, `> $(…)`; see *Write-target outcomes* below) — when the session's mode resolves ask-candidates by itself (`auto` / `bypassPermissions` / `dontAsk`), which hands the call back to the normal pipeline. (Silence, not the harness's `defer` decision: `defer` is print-mode only — an interactive session ignores it, a non-interactive one, `claude -p` or a subagent, parks the call and ends its run.) Any other mode, and an absent or unrecognised one, keeps emitting `ask`, which lets Claude Code surface a `PermissionRequest`. |
| `PermissionRequest` | `*` | `permission_request_hook.py` | Send the request to Telegram via the relay, long-poll for the answer, map it to an allow/deny/stop/whitelist/reply decision. Also handles `AskUserQuestion`. timeout 43200s. |
| `PostToolUse` | `*` | `posttool_hook.py` | If the request was resolved in the terminal instead, cancel the relay message (strip buttons) so the Telegram prompt goes dead. |
| `Notification` | `idle_prompt` | `notification_hook.py` | When the session goes idle, forward the agent's **last message** to Telegram as a notification — conditional on the session being operator-started (see below). |
| `Notification` | `permission_prompt` | `spawn_producer_hook.py` | Epic-10 producer: record a `permission_prompt` lifecycle event on the tracked worker's handle and event log; set `permission_pending` on the handle. Handle-gated; no-op for untracked sessions. |
| `UserPromptSubmit` | `*` | `spawn_producer_hook.py` | Epic-37 turn-start recording: append a `turn_start` event to the tracked worker's lifecycle log so `watch`/`status` can answer "is a turn open" without reading the transcript. Handle-gated; no-op for untracked sessions. |
| `Stop` | `*` | `spawn_producer_hook.py` | Epic-10 producer: authoritative turn-end. Update handle state to `idle` (clean stop) or `running` (background work outstanding), write `stopped_at`, append `stop` lifecycle event. Handle-gated. |
| `SubagentStop` | `*` | `spawn_producer_hook.py` | Epic-10 producer: freshness update when a background subagent completes; append `subagent_stop` lifecycle event. Handle-gated. |
| `SessionEnd` | `*` | `spawn_producer_hook.py` | Epic-10 producer: mark handle `terminated`, append `session_end` lifecycle event. Handle-gated. |
| `UserPromptSubmit` · `Notification[permission_prompt]` · `Stop` · `SessionEnd` | `*` / `permission_prompt` | `keep_awake_hook.py` | Task 44: hold one logind `sleep:idle` inhibitor per working session, via a detached `systemd-inhibit … --watch` process that exits when the owning `claude` process exits (pidfd) or the session goes idle; on GNOME, a companion also holds GNOME's suspend inhibitor until just after it. Not handle-gated: every session. See [docs/keep-awake.md](docs/keep-awake.md). |

Several features register on the same event (`Stop` has both `spawn_producer_hook.py` and `keep_awake_hook.py`). The installer owns hook entries per **(event, script)**: installing or uninstalling one feature never touches another feature's entries on a shared event.

### Settings root (epic 41)

The payload `cwd` follows the agent's `cd`; Claude Code keeps applying the
launch directory's project settings after one. So the hook reads, and the
Telegram Whitelist button writes, `.claude/settings.json` / `settings.local.json`
at one directory: `project_key.resolve_settings_root(cwd)` =
`CLAUDE_WORKSPACE_DIR` → `CLAUDE_PROJECT_DIR` → git top level of `cwd` (else
`realpath(cwd)`; never the main checkout, a worktree's settings are its own).
`permission_request_hook.py` stores it on the row as `settings_root`; the router
(card annotations, Whitelist write) and the permissions MCP classifier use the
row's value, because they run later in other processes without the session's
environment. Rows without it (written before epic 41) fall back to the git top
level of `row.cwd`. The validator's `workspace_dir` is still the payload `cwd`;
the settings root joins the redirect / `rm` roots as one of the write roots below.

### Write roots (epic 41, task 41-02)

The redirect gate and the `rm` shortcut accept a target inside the payload
`cwd`, `/tmp`, or one of the extra roots `pretool_hook.compute_write_roots`
computes from the payload, the environment and the mode — what Claude Code
itself treats as in-bounds, read only from sources the agent and the repo cannot
write:

- the project root (the settings root above);
- `permissions.additionalDirectories` from `~/.claude/settings.json` only
  (absolute and `~/` entries; none inside `~/.claude`; `--add-dir` is not
  visible to hooks);
- in `DEFERRING_MODES` only, until 41-04 verifies that Claude Code writes memory
  without a prompt in `default` (brd H5): the session's own auto-memory
  directory, `dirname(transcript_path)/memory` for a
  `~/.claude/projects/<key>/<id>.jsonl` transcript, plus the main checkout's
  `<key>/memory` for a linked worktree that the main checkout's
  `git worktree list` registers and whose key passes an encoding self-check
  (`project_key.encode_cli_project_key`, every non-alphanumeric → `-`, must
  reproduce the transcript's key). A user-level `autoMemoryDirectory` replaces
  it; `autoMemoryEnabled: false` removes it. Project and local settings are
  never read for any of these.

Protected paths stay refused inside every root, the new ones included:
`<root>/.claude/settings.json`, `settings.local.json` and `hooks/` (for an
unresolvable target the whole `<root>/.claude/`), and all of `~/.claude/` except
the own memory dir (`~/.claude/projects/<key>/memory`; a sibling key, the own
key outside `memory/` and `~/.claude/settings.json` stay protected). `rm` also
refuses a protected path or a directory holding one. Workspace-binary execution
keeps `cwd` + `/tmp` only.

`permission_request_hook.py` calls the same helper on its own payload and stores
the result on the row as `write_roots`; the router card and the permissions MCP
classifier pass the row's `write_roots` to the validator (rows without it get
none), and `find_deny_collision`, which has no row, passes none. Replay
(`pretool_hook.py` with log lines on stdin) gets the project root and
`additionalDirectories` but no memory root: log entries carry no
`transcript_path`.

### Write-target outcomes (epic 41, task 41-03)

`BashPermissionValidator._redirect_target_outcome` gives every write target one
of three outcomes. **Allowed**: it resolves inside the roots and is not
protected, or it is unresolvable and passes every rule R0–R6 of
`_unresolved_target_refusal`. **Outside** (`ask_kind: 'risk'`, asks in every
mode): it resolves outside the roots or into a protected path, or an R-rule
refuses it for an escape the gate can name — a literal anchor outside or
protected, a literal `..`, `.claude` in the text, an unexpandable `~user`, an
escaping or protected entry on disk, an unreadable word. **Unresolved**
(`ask_kind: 'unknown'`, silent in `DEFERRING_MODES`): refused only because the
gate cannot read it — no literal anchor (`$f.out`, `"$S/.env"`, `$(…)`,
`{a,b}`, the depth-cap marker), a construct in a directory position, or a
final-segment construct holding `/`, under a literal directory inside the roots
(`pretool_hook.UNRESOLVED_REFUSALS`; any other refusal is outside). An outside
target wins over unresolved ones. The result carries `redirect_targets`
(outside) and `unresolved_redirect_targets`; the card lists the latter under
"Write targets the hook could not resolve", and the permissions MCP tiers a row
with either list non-empty human-only.

### permission_state_store.py — cross-hook coordination

Hook invocations are separate processes, so they coordinate through a local
JSON state store keyed by `request_id`. It records state
(`pending`/`allow`/`deny`/`stop`/`whitelist`/`reply`/`resolved_terminal`), the
chosen decision, and the relay `telegram_message_id`. This is how the
`PermissionRequest` long-poll and the `PostToolUse` terminal-resolution signal
race each other: whichever resolves first wins, and the loser is cancelled.

---

## The relay HTTP API

`RelayClient` (sync, `httpx`) is the only thing the hooks use. Endpoints:

| Method & path | Purpose |
|---------------|---------|
| `GET /health` | liveness |
| `GET /v1/installations/me` | who am I / is the chat bound |
| `POST /v1/bindings/request` | start pairing → returns `BIND-XXXX-XXXX` |
| `GET /v1/bindings/{code}` | poll binding status |
| `POST /v1/messages` | send a message (`kind`, `text`, `keyboard`, `reply_required`, `ttl_sec`, `group_id`/`group_total`); idempotent via `Idempotency-Key` |
| `PATCH /v1/messages/{id}` | edit text |
| `DELETE /v1/messages/{id}` | delete |
| `POST /v1/messages/{id}/cancel` | strip keyboard + mark cancelled |
| `GET /v1/messages/{id}/answer?wait=N` | **long-poll** for the answer (parks on a waiter up to `N`s; 204 = keep polling) |
| `GET /v1/answers?after=&after_seq=&wait=N` | the installation's **answer feed** (epic 51; below): answered rows, 204 on timeout |
| `POST /telegram/webhook/{secret}` | Telegram → relay update delivery |

### The answer feed (epics 23, 51)

`GET /v1/answers` returns this installation's `answered` rows, at most 500 per
call, long-polling up to `wait` seconds (204 on timeout). Each row is `{id, kind,
answer_text, via, option_idx, answered_at, answer_seq}`. This section is the
canonical description of the wire contract; the operator-facing behaviour is in
`docs/async-questions.md`.

- **`answer_seq`** (schema v6, `messages.answer_seq`, unique where not null) is
  a number the database allocates, by trigger, in the transaction that flips a
  row to `answered`: `MAX(answer_seq) + 1`. Every answered row has exactly one;
  no Python call site allocates. Rows already answered when v6 is migrated are
  numbered in `(answered_at, id)` order. Every feed row carries it, in both
  modes below.
- **`after_seq`** (optional query parameter): rows with `answer_seq > after_seq`,
  ordered by `answer_seq`. When it is present it wins and `after` is ignored.
  **Why:** `after=<id>` pages by message id, so a message answered after a
  higher-id one was already returned is never returned again; the id cursor
  lost it. The cursor must be the answer order, which is what `answer_seq` is.
- **`after`** (without `after_seq`): exactly the old query, rows with `id >
  after` ordered by id, plus the extra `answer_seq` key. Old listeners are
  unaffected.
- **`GET /v1/messages/{id}/answer`** (`AnswerResponse`) gains optional
  `answered_at` and `answer_seq`, `null` unless the row is answered.
- **Client:** `RelayClient.get_answers(after, wait, after_seq=None)` sends
  `after_seq` only when it is not `None`. `RelayClient.get_answer(message_id)`
  is one `wait=0` look at the per-id endpoint, returning `{state, answer,
  answered_at, answer_seq}` (`{"state": "open"}` for a 204); a 404 means the
  message is not this installation's.
- **Listener cursors.** The listener keeps both: the id watermark (still
  advanced, so a relay rollback degrades to the old behaviour rather than to a
  replay) and a per-feed `seq_watermarks` entry. It sends both, and treats a
  page as seq-ordered when any row carries `answer_seq`. A feed with no seq
  watermark polls with `after_seq=0`, which is a full replay: that is the
  migration (see the operator guide).
- **Rollout in either order** (`tasks/51_answer_feed_out_of_order_loss/architecture.md` §3):

  | listener | relay | result |
  |---|---|---|
  | old | old | as before |
  | old | v6 | as before (`after=` path; rows carry an extra key) |
  | new | old | as before (`after_seq` ignored, no `answer_seq`, the id cursor advances) |
  | new | v6 | fixed |

`MessageKind` is `question | permission | notification`. `reply_required`
controls whether Telegram shows a force-reply prompt. Answerability is per
`message_id`, **not** gated by kind — a `notification` with `reply_required` is
answerable like any other message.

### Idempotency

`POST /v1/messages` hashes the **actual body** under the `Idempotency-Key`.
Replaying the same key with an identical body **replays** the stored response
(no double-send); a different body returns **422**. (The idle-notification hook
exploits this: it derives its key from the composed message text so a re-fired
idle prompt for the same state can't double-post.)

### Waiters & long-poll

`waiters.py` is an in-process registry keyed by `message_id`. When a webhook
records an answer it calls `waiters.notify(message_id)`, waking any in-flight
`GET …/answer` long-poll. **Crucial consequence:** an answer only gets acted on
if *someone on the originating machine is long-polling that `message_id`*. There
is no background drain — the waiting process is the actor.

### reaper.py

A server background task that runs every 30 s. Each tick has five passes:

1. **Expiry pass** — rows `state='open' AND expires_at < now`: transition to
   `'expired'`, best-effort text re-render (to strip `#unanswered` — see below),
   keyboard strip, delete any live nudge, wake waiters, evict waiter registry.
2. **Cleanup sweep** (epic 19-04) — rows that have **left** `open` still carrying
   a `render_dirty = 1` flag or a `nudge_tg_message_id IS NOT NULL`. This is the
   backstop for `_record_answer` — the fifth terminal path (brd §2.2) — which
   flips state in SQLite and performs **no Telegram call at all**, leaving the tag
   and the nudge to the hook's subsequent PATCH. When the machine sleeps or the
   hook dies between the flip and the PATCH, the cleanup sweep removes both within
   one tick. **Why a sweep and not an eager edit at flip time:** adding
   `editMessageText` to the hottest path in the system (every ungrouped button tap
   and plain-text reply) costs two edits on a path that already has one (the
   hook's PATCH lands milliseconds later with the baked `✅` text), only gains
   anything in the failure case, and drags nudge deletion onto that hot path
   unnecessarily. The reaper's answer — at most one tick of delay in the failure
   case — is strictly better (state.md 2026-08-16, invariant 10).
3. **Nudge pass** (epic 19-04) — rows `state='open' AND next_nudge_at IS NOT NULL
   AND next_nudge_at < now`, coalesced to one nudge per group and one nudge per
   chat per tick. `next_nudge_at NULL` (the default for unconfigured chats) is the
   gate that keeps the pass a no-op for uninterested chats — no SELECT hits the
   table unless at least one chat ran `/nudge on`.
4. **Binding codes** — no action; the `GET /v1/bindings/{code}` endpoint already
   returns HTTP 410 for expired codes.
5. **Idempotency key purge** — rows older than 24 h are deleted.

---

## SQLite schema (v3)

Three tables carry the relay's durable state. All queries use WAL mode.

### `installations`

Maps an installation token to a Telegram chat. One installation per machine;
many installations can bind to the same `telegram_chat_id`.

### `messages`

One row per relayed message. Key columns:

| Column | Purpose |
|--------|---------|
| `id` | Relay message id (not the Telegram message id) |
| `telegram_chat_id` | Destination chat |
| `telegram_message_id` | The message's id in Telegram (from the send response) |
| `kind` | `question \| permission \| notification` |
| `payload_json` | **Canonical, always-untagged body** — the source of truth for all renders. Every writer keeps it current; the PATCH endpoint writes the client's text back here so that the cancel and expiry renders never re-render from a stale payload (invariant 1 of epic 19). |
| `state` | `open \| answered \| denied \| cancelled \| expired` |
| `expires_at` | Wall-clock TTL deadline (not active-time) |
| `nudge_count` | How many nudge-replies have been sent for this row |
| `next_nudge_at` | When the next nudge is due (active-time arithmetic); `NULL` when nudges are off or the ladder is spent |
| `nudge_tg_message_id` | The Telegram message id of the row's current live nudge; `NULL` when none |
| `answer_seq` | (schema v6) The answer order: allocated by a trigger when `state` becomes `answered`; `NULL` for every other row. The answer feed's cursor (see "The answer feed") |
| `render_dirty` | `1` when `_record_answer` has flipped the state but the hook's PATCH has not yet re-rendered the text; the cleanup sweep uses this to remove the tag and the nudge asynchronously |

Indexes: `messages_state_expiry (state, expires_at)` covers the expiry pass;
`messages_nudge_due (state, next_nudge_at)` covers the nudge pass;
`messages_render_dirty (render_dirty)` covers the cleanup sweep.

### `recipients` (epic 19)

Per-chat availability and nudge configuration. Keyed on `telegram_chat_id`
(not `installations.id`) because many installations bind to the same chat —
availability is a property of the human, not the machine (brd §2.1).

| Column | Purpose |
|--------|---------|
| `telegram_chat_id` | Primary key |
| `tz` | IANA timezone string (`Europe/Berlin`); `NULL` means UTC assumed |
| `windows_json` | Canonical availability spec string (`mon-fri 09:00-19:00`); **not JSON** despite the column name — read with `availability.parse_windows`. `NULL` means always available |
| `nudge_enabled` | `1`/`0`; `0` by default so `next_nudge_at` is never seeded on an unconfigured chat |
| `nudge_schedule` | Comma-separated active-time intervals (`15m,45m,3h`); `NULL` means use the server default |

An absent `recipients` row is valid and means: always available, nudges off —
identical behaviour to before epic 19.

---

## `#unanswered` — relay-owned tag (epic 19)

**`payload_json.text` is the canonical body and is always untagged.** A single
`render_body` function (in `render.py`) is called by *every send and every edit*
and appends a trailing `#unanswered` line iff the row is `state='open'` and
`awaits_human` is true. No call site decides tagging for itself; the tag exists
only in the render layer (brd §4.2, epic 19 invariant 2).

**`awaits_human`** is true for a row whose `kind` is not `notification` and that
has `reply_required`, a keyboard, or a `group_id`. Idle-session notifications are
explicitly excluded — `#unanswered` means *an agent is blocked on you*, not "a
session finished" (brd §4.1, invariant 7).

**Why one function and not per-call-site decisions:** five terminal paths exist
(brd §2.2), three of which do not currently edit the message text. Keeping the
tag correct across all five without a single render chokepoint requires every path
to know about and correctly handle the tag — a fragile invariant. One `render_body`
called by every send and edit makes the invariant hold by construction and makes a
retried PATCH idempotent (a client that appends `#unanswered` to its own text is
stripped and re-rendered, not doubled).

**Where to look in `app.py`:** the PATCH endpoint (`patch_message`, `app.py:735`) is the most
important caller because it (a) writes the client's text back into `payload_json`
and (b) calls `render_body` before the Telegram edit, so the tag round-trips
correctly on every hook-side finalization.

---

## Relay-local commands (epic 19)

`/tz`, `/hours`, `/nudge`, `/me` are handled directly in the webhook handler
beside `/bind` (`app.py`). They read and write the `recipients` table and involve
no queuing and no machine.

**These are relay-local, not queue-backed.** Epic 16 plans a command queue (the
`commands` table) for operations that must reach a specific machine — starting a
session, injecting a reply. The availability commands are in a different
category: they affect server-side state only and do not need to reach any
machine. Confusing the two leads to over-engineering (the availability commands
would need a listener on every machine) or under-engineering (queue-backed
commands would not work when no machine is connected). The guard in `app.py` that
ignores slash commands except `/bind` was extended additively to handle these
four new ones above the existing guard, so they cannot be recorded as message
answers.

The operator equivalents are `relay-admin recipients` subcommands (`list`,
`set-tz`, `clear-tz`, `set-hours`, `clear-hours`, `set-nudge`,
`set-nudge-schedule`) which talk directly to the SQLite database.

---

## Inbound Telegram dispatch (`_handle_update`)

Two answer paths (`app.py`):

- **Button tap** → `callback_query`; `callback_data` decodes to
  `(message_id, option_idx)` (packed to fit Telegram's 64-byte limit), recorded
  as the answer.
- **Free-text reply** → if the Telegram message has `reply_to_message_id`, the
  relay looks up the **exact** message by `(chat_id, telegram_message_id)` and
  attributes the answer to it (and thus to its installation). This is what makes
  **threaded replies route to the correct machine** even when several
  installations share one chat. If the `reply_to` matches no *open* message the
  update is dropped — it is **not** downgraded to the fallback (doing so
  mis-threaded replies aimed at since-resolved messages).
- **Fallback** (no reply-to, bound user only): attribute to the single open
  message in the chat — but **only when exactly one target is open** (a question
  group counts as one target). With multiple open messages (e.g. several idle
  sessions) the reply is ambiguous, so the relay ignores it and nudges the user
  to use Telegram's Reply. Idle notifications are therefore sent **without**
  force-reply: a chat-wide force-reply auto-targets the newest notification and
  would mis-thread a reply onto the wrong session.

---

## End-to-end flows

### Permission request

```
Claude wants to run a tool
        │  PreToolUse(Bash): pretool_hook → allow? ──► yes ──► runs, done
        │                                   ├─ deny ──► blocked, done
        │                                   ├─ silent ─► pipeline decides
        │                                   │            (auto classifies,
        │                                   │             bypass allows,
        │                                   │             dontAsk denies);
        │                                   │            only a prompt it
        │                                   │            raises comes back here
        │                                   └─ ask / other tool
        ▼
PermissionRequest: permission_request_hook
   create state-store request ──► telegram_permission_router.send_permission_message
        │                                   │ POST /v1/messages (buttons: Allow/Deny/Stop/Whitelist)
        │                                   ▼
        │                            relay → Telegram
        │  long-poll GET /answer  ◄──────────────────── user taps button (webhook → waiter)
        │  (races PostToolUse "resolved_terminal" in the state store)
        ▼
   map answer → decision (allow / deny / stop / whitelist / reply) ──► hook output
```

The stored row carries the session's `permission_mode`, so the Telegram card can
say who raised the prompt: in `auto` / `bypassPermissions` / `dontAsk` an
unknown-only breakdown means the harness flagged the call, not our allowlist
(epic 40). Those three modes are `pretool_hook.DEFERRING_MODES`, which the
router imports rather than restating, so the hook's silence and the card's
heading can never name different sets.

### AskUserQuestion

One child request per question, tied by a shared `group_id` so the relay keeps
all sibling keyboards live until every question is answered. Buttons carry
`qa<N>` values; free-text replies are accepted too. Answers are assembled into
`updatedInput.answers`. Falls back to the native terminal UI if Telegram is
unreachable or the user answers in the terminal.

**Multi-destination routing (epic 15, opt-in per workspace):** when
`.claude/roles.toml` is present, an agent can prefix the `header` field with
`@alias` (e.g. `@ux Layout`) to route the question to a specific human role.
The router parses the alias, resolves it through the binding chain in
`~/.config/claude-tg-relay/config.toml`, and sends the group to the role's
Telegram chat instead of the default one.  If the role is unreachable the
question falls back to the default role with an explanatory note in the message.
One call always maps to one role — mixed aliases are rejected with a deny that
names both and instructs the agent to split into separate calls.  A workspace
with no `roles.toml` behaves exactly as before: single default destination,
no new fields.  `claude-roles` (the `shell/claude-roles` diagnostic) shows the
resolved destination and escalation for each role in the current workspace.

### Idle notification (current)

```
Session goes idle ──► Notification(idle_prompt): notification_hook
   origin gate: session_started_by_agent(amux_name, session_id)?
     yes (tracked amux-spawn handle matches this session) → silent
     no  (no handle, or handle belongs to a different session) → continue
   suppressed while async background agents still run
   extract last MAIN-agent text from the transcript (skip sidechain/tool-only/thinking)
   HTML-escape + tail-truncate to ~3800 chars
   send_idle_notification → POST /v1/messages (kind=notification, no buttons)
   → relay → Telegram   (fire-and-forget; no reply consumed today)
```

**Precision note (epic 37):** the `session_started_by_agent → silent` branch
above is **unchanged**. Agent-spawned sessions do not page a human and never
will. The idle fact is not lost — `spawn_producer_hook` records it as a `stop`
lifecycle event in the worker's `~/.amux/spawn/<name>.lifecycle.jsonl` at the
instant `Stop` fires. `notification_hook` does **not** gain a second sink;
the human Telegram path is byte-identical with what it was before epic 37.

---

## Host environment: amux

Sessions are commonly launched under **amux** (`amux.io`,
github.com/mixpeek/amux), a phone-friendly Claude Code session manager that wraps
each session in **tmux**. Relevant facts:

- amux starts each session as a tmux session named **`amux-<CC_NAME>`** with the
  window named `<CC_NAME>`, e.g. `tmux new-session -d -s amux-hyppie-flow …
  claude …`. From inside a session, `tmux display-message -p '#{session_name}'`
  yields `amux-<name>`; stripping `amux-` gives the amux session name.
- Per-session config lives in `~/.amux/sessions/<name>.env` (`CC_NAME`,
  `CC_DIR`, `CC_FLAGS`). **These are not exported into the session environment**,
  and a session's working directory need not equal its registered `CC_DIR`.
- `CLAUDE_CODE_SESSION_ID` *is* present in the session env (set by Claude Code).
- amux exposes a CLI (`amux send <name> <text>` injects text+Enter via
  `send-keys`; `amux peek <name> [lines]` reads pane output) and a REST API at
  `$AMUX_URL` (default `:8822`) backed by `amux-server.py`, auth token at
  `~/.amux/auth_token`.
- **This repo requires a *forked* amux, not upstream 0.3.0.** Epic 10's spawn
  chain needs launch behaviours the stock CLI does not expose — `--no-attach`,
  `--no-default-model`, env propagation via `update-environment`, and
  `--session-id` kept out of `CC_FLAGS`. Install it with **`./install-amux.sh`**
  (clone → branch → verify → `/usr/local/bin/amux`, CLI only) **before**
  `install.sh`; the two are coupled only at runtime, since
  `amux-spawn` resolves `amux` from `PATH`. Details and the pinned commit:
  [tasks/12_amux_extensions.md](./tasks/12_amux_extensions.md). Note the fork
  does **not** bump `CC_VERSION` — `amux --version` still prints `0.3.0`, so the
  installer's feature probe, not the version string, is what distinguishes fork
  from upstream.

This is the substrate the **reply-from-Telegram** feature (task 09) builds on:
amux's `send` is the only available way to inject a remote reply as a new user
turn into a running interactive session.

---

## Tracked-worker lifecycle (epic 37)

`amux-spawn spawn` creates a **tracked handle** at
`~/.amux/spawn/<name>.json`. Epic 10 established this handle as durable state
for a worker session. Epic 37 adds a companion artifact:

**`~/.amux/spawn/<name>.lifecycle.jsonl`** — append-only, per-session event
log written by `spawn_producer_hook.py` via `lifecycle_events.py`. One JSON
line per lifecycle transition:

| Event | Hook | Meaning |
|-------|------|---------|
| `turn_start` | `UserPromptSubmit` | A new user turn has been submitted to the worker. |
| `stop` | `Stop` | Turn ended. `state` is `idle` (clean) or `running` (background work outstanding). Carries `last_message` and `stopped_at`. |
| `subagent_stop` | `SubagentStop` | A background subagent completed. Freshness update only. |
| `permission_prompt` | `Notification(permission_prompt)` | Worker is blocked on a permission decision. |
| `session_end` | `SessionEnd` | Worker process exited. Handle transitions to `terminated`. |

**Key invariants:**

- The log is written *after* the handle update, so a consumer reading the log
  always finds a handle that matches or supersedes the event it just read.
- Records are bounded to 4000 bytes (below `PIPE_BUF`) so a single
  `O_APPEND` write is atomic — no lock, no `fsync` on the session's hot path.
- The log survives `amux-spawn rm`. Epic 37's BRD §6 requires a run to be
  reconstructable from the streams after its workers are reaped; removing the
  log on reap would break that.
- `session_id` is on every record, so a reused handle name accumulates events
  from successive sessions in one file and a reader can partition by session.
- Codex workers keep their own `.events.jsonl` (Codex provider format);
  `.lifecycle.jsonl` is Claude-only and the two suffixes are deliberately
  distinct.

**State derivation** is a pure reducer over the event log (`37-02`). No
status answer may depend on a transcript file's existence, mtime, or
contents. Transcript-derived diagnostics (e.g. `_reason_context`'s
`foreground_tool`) may remain as strictly additive context that is absent
without a transcript; they change no verdict.

**`amux-spawn watch`** (epic 37) is the subscription surface built on top of
the log. One invocation supervises N workers at once:

```bash
amux-spawn watch --run-id <run-id> [--debounce 8s] [--since <cursor>]
amux-spawn watch --handle worker-001 --handle worker-002   # ad-hoc
amux-spawn watch --run-id <run-id> --block                  # edge-triggered
```

Streaming mode (default) emits level-triggered JSON digests; block mode
prints each settled handle and exits 0 when all are done. See
`docs/amux-spawn-fleet-supervision.md` for the full operator guide.

---

## Model profiles (epic 13)

Model/provider configurations are stored as structured TOML at
`~/.claude/profiles.toml`. Each profile defines env vars for a specific
model backend (Anthropic native, GLM, DeepSeek, Kimi, local, etc.).

**File structure — three sections:**

```toml
[vars]              # interpolation-only; ${name} refs, never exported
[all-profiles]      # env vars applied to EVERY profile (overridden per-profile)
[profile.<name>]    # per-profile env vars; <name> becomes the shell alias
```

Merge order: `[all-profiles]` → `[profile.X]` (profile wins on collision).
Both layers support `${var}` interpolation from `[vars]`.

**Shell aliases** are auto-generated at source-time by `shell/amux-spawn.bash`
(calls `emit_shell_functions()` in `amux_spawn_lib.py`). Each alias checks for
`amux-spawn` on PATH: if present, routes through `amux-spawn spawn --profile
<name>` (tracked session, Telegram); if absent, exports env in a subshell and
exec's `claude` directly (same model, no tracking).

**Profile loader** lives in `amux_spawn_lib.py` — pure functions, no side
effects. `resolve_profile(name)` returns the merged env dict; `amux-spawn`
exports those vars into its own process before the create-detached-under-lock
flow (env reaches child via tmux `update-environment`, no `ps` leak).

**Install:** `install.sh` copies `shell/profiles.example.toml`
to `~/.claude/profiles.toml` if the file does not exist (never overwrites).

**Inspection:** `amux-spawn profiles` prints one block per profile — name,
provider (host of `ANTHROPIC_BASE_URL`, else `anthropic`) and every model tier
the profile sets, labelled by the alias `--model` accepts. A pinned
`ANTHROPIC_MODEL` and a `CLAUDE_CODE_EFFORT_LEVEL` are annotated because both
override what the spawn flags select. Models only — no auth vars — so the
output is safe to quote. `--json` emits the full resolved env with credential
values replaced by `<redacted>` (keys preserved; a key is a credential when an
underscore-delimited segment of its name is `TOKEN`/`SECRET`/`KEY`/`PASSWORD`/
`PASS`/`PAT`/`AUTH`/`CREDENTIAL`, so `PATH` is not caught). `--no-redact` opts
out and is the only unsafe-to-quote form. Agent-facing guide:
`docs/amux-spawn-model-selection.md`.

---

## Human roles for AskUserQuestion (epic 15)

Role routing is opt-in and workspace-scoped: a workspace with no
`.claude/roles.toml` behaves exactly as before — same destination, same
rendering, no new fields.

### Configuration — two files, deliberate split

**`.claude/roles.toml`** (committed, workspace vocabulary) defines aliases,
titles, the default role, and per-role escalation policy.  It carries **no
role descriptions** and no tokens: descriptions are free-form prose for an agent
to read in `CLAUDE.md`; tokens are per-machine secrets.  See
`docs/roles.example.toml` for a copy-paste template.

**`~/.config/claude-tg-relay/config.toml`** (per-machine, never committed)
binds each role alias to an installation token or a reference to another role.
A value starting with `rly_` is a real token; anything else is a role reference
resolved transitively.  Per-workspace overrides go in
`[workspace.<id>.roles]` and `[workspace.<id>.escalate_after]`.

### Resolution precedence

For role `R` in workspace `W` the binding lookup is:

1. `[workspace.W.roles].R`
2. `[roles].R`
3. Top-level `installation_token`, **only** if `R` is the default role.
4. Unresolved → fall back to the default role with an explanatory note in the
   Telegram message body.

Escalation follows the same four-level shape
(`[workspace.W.escalate_after].R` → `[escalate_after].R` → per-role →
top-level).

### @alias → role → token routing chain

An agent addresses a role by prefixing `header` with `@alias` (e.g.
`@ux Layout`).  The router:

1. Strips the prefix and identifies the role from `catalog.alias_index`.
2. Resolves the binding chain to a token (or falls back to the default role).
3. Sends the message group to that token's installation.
4. If `escalate_after` fires, a duplicate group goes to the default
   destination (not when the target is in the sender's own chat); the first group to finalise wins and the other is patched +
   cancelled.

### Constraints

Two facts about the relay shaped every decision:

* **`AskUserQuestion`'s input schema is closed** — `additionalProperties: false`
  at both levels.  The role tag rides in the `header` string because no new
  field can be added.
* **Question groups are scoped to a single chat** — `_load_group_members`
  filters by `telegram_chat_id`.  A group split across two chats can never
  finalise, which is why **one call addresses exactly one role** and mixing is
  rejected with a deny.

### Diagnostic

`claude-roles` (installed to `~/.claude/shell/` and symlinked into
`~/.local/bin/`) shows each role's resolved destination, escalation setting, and
any config errors without ever printing token material.  `claude-roles --check`
probes the relay for each distinct token and reports `bound` / `not bound` /
`invalid token`.

---

## Async question path (epics 23, 46)

A separate, non-blocking channel: an agent writes a question to a workspace
queue file and sends it to Telegram in one MCP call, then exits.  The answer
arrives hours or days later, applied by a resident listener with no session
running.

### Component map

```
agent ──mcp__questions__ask──► questions-mcp/server.py
                                   │
                                   ├─ questions_store.py ──► docs/questions/*.md
                                   │                          (workspace, git-tracked)
                                   ├─ roles_config.py ──────► role → token
                                   └─ RelayClient ─────────► POST /v1/messages
                                                              (never_expires, escalate_to)
                                            │
                                            ▼
                                    relay: messages row
                                            │  human answers
                                            ▼
                                   questions-listen ──GET /v1/answers?after=&after_seq=&wait=25──┘
                                       │ (systemd --user, one per machine)
                                       ├─ index lookup: message_id → workspace_id, qid
                                       ├─ questions_store.apply_answer()  ──► queue file
                                       ├─ PATCH /v1/messages/{id}  ──► ✅ answer
                                       └─ advance watermark
```

### Key invariants

- **The file write precedes the relay call and is fsynced** — no crash can
  produce a Telegram message referring to an entry that does not exist.
- **The watermark advances only after a terminal outcome** (applied, or moved to
  `pending`) — a crash replays, never drops. Since epic 51 there are two
  watermarks (id and answer sequence), both advanced in the row's terminal
  write, and a reconcile pass that moves neither (see "The answer feed" and
  `docs/async-questions.md`).
- **Applies are idempotent on relay message id** — every retry checks for an
  existing answer block before inserting.
- **`questions_store.py` is the only module that parses or writes a queue file**
  — the MCP server and the listener both import it; neither reimplements any part
  of the format.
- **Absent `[questions]`, nothing changes** — every existing flow is byte-identical
  with the listener stopped and no config present.

### Withdrawal, and ids that hold across machines (epic 46)

- **`withdraw`** is the only way to close a question without an answer: the
  store flips the status to the workspace's withdrawn word and records the
  reason; `questions_ops` then patches and cancels the relay message, and the
  relay's cancel reaches an escalated copy.  The file is written first and
  decides a race: an answer applied first makes the withdrawal a refusal; an
  answer that arrives afterwards is recorded as a *late answer* and changes no
  status.  More generally, **an answer flips the status only from open.**
- **`[questions] sync`** (`off` by default) puts git under the tools.  With
  `push`, `questions_git.run` wraps each store mutation: fetch, run the mutation
  in a *capture* (an overlay — nothing reaches the disk), build a commit on the
  upstream tip with a private index, push it by hash, and only then write the
  file and `git commit --only` it.  A rejected push re-allocates the id for
  free.  **Only queue files are ever pushed and the checkout is only touched
  through a pathspec** — the local branch is never pushed, checked out, rebased
  or merged.  Every degraded state (detached HEAD, a rebase in progress, no
  network, the primary checkout on another branch) writes the entry anyway,
  reports why, and marks the repository pending in
  `<git-dir>/claude-questions-sync.json`; the listener and
  `claude-questions --sync` retry.
- **`claim`** reserves ids in a ledger file for questions filed by hand; the
  ledger is synced like any other write and read by allocation.
- **`questions_store.py` is still pure** — files only.  `questions_git.py` is
  the one module that starts a subprocess, and with `sync = "off"` it starts
  none.
- The store's lock lives in the git directory, not the queue directory.
- With `sync` on, the engine registers a **merge driver** for the queue files
  in the clone's local git configuration (`.git/config`,
  `.git/info/attributes`; nothing tracked), so the operator's own `git pull`
  merges them entry by entry.  `[questions.git] merge_driver = false` turns
  that off.

Design detail: `tasks/46_questions_withdraw_and_claims/`.

### The listener index

`~/.claude/async_questions.json` maps relay message ids to workspace routing
entries (workspace_id, anchor mode, queue-file path relative to the resolved
root, qid) and, once settled, the entry's `outcome`, `closed_at` and the
`token_fp` of the installation that sent it.  The watermarks advance after each
terminal outcome.  The routing
entry is what lets the listener re-resolve the workspace at apply time rather
than trusting a captured absolute path.

### Diagnostics

`claude-questions` shows the workspace queue state, the listener's connection
state and watermark, and any pending applies.  `--check` probes the relay for
each distinct token.  `--check-contract` reports queue-file conformance.
`--reindex` rebuilds missing index entries from `**Dispatched:**` markers in the
queue files — the recovery path for a failed index write.  `--apply-relay ID
[--force]` applies one answer the listener never did (epic 51).  `--withdraw`,
`--claim` and `--sync` are the operator's face of the epic-46 operations.

Full reference: `docs/async-questions.md` (operator guide),
`docs/questions-contract.md` (adopter contract),
`tasks/23_async_questions/architecture.md` (design detail).

---

## Testing

`tests/run_all_tests.py` aggregates unit + integration suites (decision mapper,
state store, whitelist, notification hook, pretool, permission-request
integration). The relay server has its own `relay-server/tests/`. Tests use
`FakeTelegramBackend` and patch `RelayClient`, so no network or real bot is
touched.
