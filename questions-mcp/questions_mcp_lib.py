#!/usr/bin/env python3
"""Logic behind the ``questions`` MCP server (epic 23, task 23-04).

Everything that does not need the ``mcp`` package lives here so the behaviour
can be unit-tested with the repo's plain-``python3`` suite while ``server.py``
stays a thin tool-registration shell (it is a ``uv`` single-file script and
its dependency is only installed inside uv's environment).

Four tools:

* ``ask`` — write a question entry into the workspace queue file, send it to
  Telegram as a ``kind=question`` message (``never_expires=True``), record the
  relay message id in the shared routing index, stamp ``**Dispatched:**`` and
  return the allocated id.  The file write precedes the relay call (invariant 1).

* ``notify`` — send an async statement.  With ``ack=True`` it rides
  ``kind=question`` with a single ``[ Acknowledge ]`` button so the nudge
  ladder has something to chase (invariant 10 / brd D7).  With ``ack=False``
  it is fire-and-forget and records nothing.

* ``withdraw`` — close a question that has become moot (epic 46).  The logic is
  ``questions_ops.withdraw``, shared with ``claude-questions --withdraw``.

* ``claim`` — reserve the next id(s) without asking anything (epic 46), for a
  question a session files by hand.  ``questions_ops.claim``.

Both of ``ask``'s file writes go through ``questions_git.run``: with
``[questions] sync = "push"`` the id is claimed by a commit on the upstream
branch before the entry exists locally; with the default ``sync = "off"`` it
is a plain store call and no git process starts.

Identity and config are resolved **per call**, not at startup (architecture
§4): the server is long-lived and may serve sessions in different workspaces.
``CLAUDE_PROJECT_DIR``/``PWD`` is read per invocation, and the workspace's
``roles.toml`` is loaded through the existing loader with a short TTL cache
keyed by workspace-dir path.

Ordering guarantee (invariant 1):
  1. resolve + refuse (no write yet)
  2. ``create_entry`` — append + fsync (durable write)
  3. ``send_message``  — relay call (best-effort)
  4. ``add_message_entry`` — index write
  5. ``mark_dispatched`` — stamp entry
  6. return

A crash anywhere in steps 3-5 leaves a written entry and returns
``dispatched: false`` with the allocated id.  The reverse (Telegram message
with no queue entry) cannot happen.
"""

from __future__ import annotations

import html
import importlib.util
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


# ---------------------------------------------------------------------------
# Hook imports
#
# The server runs from the checkout (the installer registers ``server.py`` in
# place, like context-mcp and permissions-mcp), so importing hook modules from
# the repo keeps them in lockstep with the repo version.
#
# ``CLAUDE_HOOKS_REPO`` is exported by the installer's MCP registration; it
# wins when present so a relocated checkout still resolves, with the path
# relative to this file as the fallback.
# ---------------------------------------------------------------------------


def _resolve_hooks_dir() -> Path:
    env_repo = os.environ.get("CLAUDE_HOOKS_REPO")
    if env_repo:
        candidate = Path(env_repo).expanduser() / ".claude" / "hooks"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent.parent / ".claude" / "hooks"


HOOKS_DIR = _resolve_hooks_dir()
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import questions_store as qs  # noqa: E402
import questions_git as qg  # noqa: E402
import questions_listen_lib as qll  # noqa: E402
import questions_ops as qops  # noqa: E402
import roles_config  # noqa: E402


# ---------------------------------------------------------------------------
# Relay client bootstrap — same pattern as telegram_permission_router.py
# ---------------------------------------------------------------------------


def _ensure_relay_server_on_path() -> None:
    try:
        if importlib.util.find_spec("relay_server") is not None:
            return
    except (ImportError, ValueError):
        pass

    candidates: list[Path] = []
    env_path = os.environ.get("CLAUDE_RELAY_SERVER_PATH")
    if env_path:
        candidates.append(Path(env_path).expanduser())
    here = Path(__file__).resolve()
    candidates.extend(parent / "relay-server" for parent in here.parents)

    for cand in candidates:
        if (cand / "relay_server" / "__init__.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return


_ensure_relay_server_on_path()

#: Why the relay client could not be imported, or ``None`` when it could.
#: Reported verbatim by every send so that a broken environment (the classic:
#: ``httpx`` missing from the MCP server's uv environment) names itself instead
#: of masquerading as an unbound installation (task 45).
RELAY_IMPORT_ERROR: Optional[str] = None

try:
    from relay_server.client import (  # type: ignore[import-not-found]
        RelayClient,
        NotBoundError,
        RelayError,
    )
except Exception as _relay_import_exc:  # noqa: BLE001
    RELAY_IMPORT_ERROR = (
        f"{type(_relay_import_exc).__name__}: {_relay_import_exc}"
    )
    RelayClient = None  # type: ignore[assignment]

    class RelayError(Exception):  # type: ignore[no-redef]
        """Stand-in so the module imports without the relay client present."""

        def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
            super().__init__(message)
            self.status_code = status_code

    class NotBoundError(RelayError):  # type: ignore[no-redef]
        """Stand-in; never raised, because nothing can reach the relay.

        It must stay a *distinct subclass*: aliasing it to ``Exception`` made
        ``except NotBoundError`` swallow every failure and report "installation
        not bound" for what was an import error.
        """


class RelayUnavailableError(Exception):
    """The relay client cannot be used on this machine at all.

    Deliberately not a ``RelayError``: it is a local installation fault, not
    something the relay said, and the message must say so.
    """

_RELAY_CONFIG_FILE = Path.home() / ".config" / "claude-tg-relay" / "config.toml"

# Per-token client registry.  keyed by installation token, so two roles bound
# to the same human share one client and one connection pool.
_clients: Dict[str, Any] = {}
_clients_lock = threading.Lock()


def _client(token: str) -> Any:
    """Return a ``RelayClient`` for *token*, creating it lazily."""
    with _clients_lock:
        if token not in _clients:
            if RelayClient is None:
                raise RelayUnavailableError(
                    "the relay client could not be imported "
                    f"({RELAY_IMPORT_ERROR or 'unknown import error'}). "
                    "This is a broken installation, not a relay refusal: "
                    "re-run ./install.sh --yes in the claude-hooks checkout and "
                    "restart the session so its questions MCP server is rebuilt."
                )
            bindings = roles_config.load_bindings(_RELAY_CONFIG_FILE)
            if not bindings.server_url:
                raise RelayUnavailableError(
                    f"server_url is not configured in {_RELAY_CONFIG_FILE}"
                )
            _clients[token] = RelayClient(bindings.server_url, token)
        return _clients[token]


# ---------------------------------------------------------------------------
# Per-call workspace TTL cache
#
# Keyed by workspace_dir string.  Stores a tuple
# (timestamp, QuestionsConfig|None, RoleCatalog|None, Bindings) so that a
# long-lived server serving different workspaces never uses one workspace's
# config for another — and picks up config changes within TTL seconds.
# ---------------------------------------------------------------------------

_CACHE_TTL = 5.0  # seconds

@dataclass
class _WorkspaceCache:
    ts: float
    qs_config: "qs.QuestionsConfig | None"
    catalog: "roles_config.RoleCatalog | None"
    bindings: "roles_config.Bindings"


_ws_cache: Dict[str, _WorkspaceCache] = {}
_ws_lock = threading.Lock()


def _load_workspace(workspace_dir: str) -> _WorkspaceCache:
    """Load (or return cached) workspace config for *workspace_dir*."""
    now = time.monotonic()
    with _ws_lock:
        cached = _ws_cache.get(workspace_dir)
        if cached is not None and now - cached.ts < _CACHE_TTL:
            return cached

        qs_config = qs.load_questions_config(workspace_dir)
        catalog = roles_config.load_catalog(workspace_dir)
        bindings = roles_config.load_bindings(_RELAY_CONFIG_FILE)

        entry = _WorkspaceCache(
            ts=now,
            qs_config=qs_config,
            catalog=catalog,
            bindings=bindings,
        )
        _ws_cache[workspace_dir] = entry
        return entry


def _resolve_workspace_dir() -> str:
    """Read per-call identity: ``CLAUDE_PROJECT_DIR`` → ``PWD`` → cwd."""
    return (
        os.environ.get("CLAUDE_PROJECT_DIR")
        or os.environ.get("PWD")
        or os.getcwd()
    )


# ---------------------------------------------------------------------------
# Rate-limiting state (min_interval_s) — in-memory per workspace_id.
# The brd D12 count for max_open uses the queue file (durable); min_interval
# is a short per-process guard (30 s default) where a restart reset is fine.
# ---------------------------------------------------------------------------

_last_ask_time: Dict[str, float] = {}
_rate_lock = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Keyboard building
# ---------------------------------------------------------------------------

# Button value prefix for question options — matches existing relay convention.
_QA_PREFIX = "qa"
# Acknowledge-notification sentinel button.
_ACK_BUTTON: list[list[dict[str, str]]] = [[{"label": "Acknowledge", "value": "qa0"}]]


def _build_keyboard(
    options: List[str],
) -> Optional[List[List[Dict[str, str]]]]:
    """One button per option, value ``qa<N>``."""
    if not options:
        return None
    rows: list[list[dict[str, str]]] = []
    for i, opt in enumerate(options):
        label = str(opt)[:64]  # Telegram button text cap
        rows.append([{"label": f"{i + 1}. {label}", "value": f"{_QA_PREFIX}{i}"}])
    return rows


# ---------------------------------------------------------------------------
# Relay send helpers
# ---------------------------------------------------------------------------


def _send_async_question(
    *,
    text: str,
    keyboard: Optional[List[List[Dict[str, str]]]],
    token: str,
    nudge_schedule: Optional[str],
    escalate_after_sec: Optional[int],
    escalate_to_token: Optional[str],
    idempotency_key: str,
    provenance: Optional[str] = None,
) -> int:
    """Send a ``kind=question`` message with ``never_expires=True``.

    Returns the relay message_id.  Raises ``RelayError`` / ``NotBoundError``
    on failure; the caller catches and returns ``dispatched: false``.
    """
    handle = _client(token).send_message(
        text=text,
        keyboard=keyboard,
        kind="question",
        reply_required=True,
        ttl_sec=86400,         # ignored by relay when never_expires=True
        idempotency_key=idempotency_key,
        never_expires=True,
        nudge_schedule=nudge_schedule,
        escalate_after_sec=escalate_after_sec,
        escalate_to_token=escalate_to_token,
        provenance=provenance,
    )
    return handle.message_id


def _send_notification(
    *,
    text: str,
    keyboard: Optional[List[List[Dict[str, str]]]],
    token: str,
    nudge_schedule: Optional[str],
    kind: str,
    idempotency_key: str,
    provenance: Optional[str] = None,
) -> int:
    """Send a ``kind=question`` or ``kind=notification`` message."""
    kw: dict[str, Any] = dict(
        text=text,
        keyboard=keyboard,
        kind=kind,
        reply_required=(keyboard is not None),
        ttl_sec=86400,
        idempotency_key=idempotency_key,
    )
    if kind == "question" and nudge_schedule is not None:
        kw["never_expires"] = True
        kw["nudge_schedule"] = nudge_schedule
    if provenance is not None:
        kw["provenance"] = provenance
    handle = _client(token).send_message(**kw)
    return handle.message_id


def _is_ladder_rejection(exc: BaseException) -> bool:
    """True for the relay's HTTP 422 ``invalid nudge_schedule: …``."""
    return (
        getattr(exc, "status_code", None) == 422
        and "nudge_schedule" in str(exc)
    )


def _send_error_text(exc: BaseException, *, bind_hint: bool = False) -> str:
    """One wording for every way a relay send can fail.

    The order matters: a missing relay client is checked first so it can never
    be reported as something the relay said.
    """
    if isinstance(exc, RelayUnavailableError):
        return f"Relay client unavailable: {exc}"
    if isinstance(exc, NotBoundError):
        hint = "  Run relay-client bind." if bind_hint else ""
        return f"Relay refused: installation not bound ({exc}).{hint}"
    if isinstance(exc, RelayError):
        return f"Relay send failed: {exc}"
    return f"Unexpected error during relay send: {exc}"


# ---------------------------------------------------------------------------
# Body rendering
# ---------------------------------------------------------------------------


#: Returns the amux name of the session this process speaks for, or ``None``.
#: ``server.py`` sets it.  It is injected rather than imported because the epic
#: driver loads this module too: it speaks for a workspace, not a session, and
#: its alarms must not depend on ``amux_spawn_lib`` (``NOTIFY_IMPORT_CLOSURE``).
session_name_resolver: Callable[[], Optional[str]] = lambda: None


def _session_label(workspace_id: str) -> str:
    """The asking session's amux name (as in ``tmux ls``), else the workspace id.

    Display only: routing, idempotency keys and the index use the workspace id.
    """
    return session_name_resolver() or workspace_id


def _render_ask_body(
    title: str,
    body: str,
    options: List[str],
    label: str,
    role_title: Optional[str],
    notes: List[str],
) -> str:
    """Render the Telegram HTML body for an ``ask`` message."""

    def esc(s: str) -> str:
        return html.escape(s or "", quote=False)

    lines: list[str] = [
        f"<b>Question</b> — {esc(label)}",
    ]
    if role_title:
        lines.append(f"<i>for: {esc(role_title)}</i>")
    for note in notes:
        if note:
            lines.append(f"⚠️ {esc(note)}")
    lines.append("")
    lines.append(f"<b>{esc(title)}</b>")
    if body:
        lines.append("")
        lines.append(esc(body))
    if options:
        lines.append("")
        lines.append("<i>Tap a number below, or reply with text:</i>")
        lines.append("")
        for i, opt in enumerate(options, start=1):
            lines.append(f"<b>{i}. {esc(opt)}</b>")
    else:
        lines.append("")
        lines.append("<i>Reply to this message with your answer.</i>")
    return "\n".join(lines)


def _render_notify_body(text: str, label: str, ack: bool) -> str:
    """Render the Telegram HTML body for a ``notify`` message."""

    def esc(s: str) -> str:
        return html.escape(s or "", quote=False)

    lines = [
        f"<b>Notification</b> — {esc(label)}",
        "",
        esc(text),
    ]
    if ack:
        lines += ["", "<i>Tap Acknowledge to confirm receipt.</i>"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def ask(
    title: str,
    body: str = "",
    options: Optional[List[str]] = None,
    role: Optional[str] = None,
    tags: Optional[List[str]] = None,
    id: Optional[str] = None,  # noqa: A002 — the tool's public argument name
) -> Dict[str, Any]:
    """Write a question to the workspace queue, send it to Telegram, return id.

    Parameters
    ----------
    title:
        Short question title (becomes the Markdown heading suffix and the
        Telegram bold line).
    body:
        The question body — passed through verbatim into the queue entry and
        the Telegram message.  This is the agent's domain; the tool only
        owns the frame (invariant 6 / brd D3).
    options:
        Optional list of answer options.  Single-select only in v1 — the
        caller must not pass ``multi_select`` semantics.  Each option gets
        one Telegram button (``qa<N>`` value) and a numbered entry in the
        message body.
    role:
        Target role alias (lowercased).  ``None`` → workspace default role.
        Unresolvable (no token reachable) → refused before any write.
    tags:
        Optional list of tags appended to the heading (e.g. ``["blocks:
        phase-0.2"]``).
    id:
        Use this id instead of allocating the next one.  Accepted only if it
        was reserved with ``claim`` and nothing uses it yet (epic 46 D11).

    Returns
    -------
    dict with keys:
        id          — allocated question id (``Q-NNN``)
        file        — relative path of the queue file inside the workspace
        dispatched  — ``True`` when the relay call succeeded
        message_id  — relay message id (``None`` when ``dispatched=False``)
        pending_answers — count of unapplied answers in the index
        sync        — what git did with the entry; present only when the
                      workspace's ``[questions] sync`` is not ``"off"``
        warnings    — present only when the send was degraded but succeeded
        error       — present (with a string) only when something went wrong
    """
    workspace_dir = _resolve_workspace_dir()
    wc = _load_workspace(workspace_dir)

    # ── 0. No [questions] section → clear error ──────────────────────────────
    if wc.qs_config is None:
        return {
            "error": (
                "This workspace has no [questions] section in .claude/roles.toml. "
                "Add one with at least `dir = \"docs/questions\"` to enable async questions."
            )
        }

    # ── 0b. No roles catalog → no token resolution ───────────────────────────
    if wc.catalog is None:
        return {
            "error": (
                "This workspace has no role catalog (roles.toml is missing or has no "
                "`default` key).  Add a [role.*] section and a `default` key to enable "
                "role-based routing."
            )
        }

    # ── 1. Resolve destination (role → token).  Refuse if unreachable. ───────
    dest = roles_config.resolve_destination(wc.catalog, wc.bindings, role)
    if dest.token is None:
        role_desc = f"@{role}" if role else "the default role"
        return {
            "error": (
                f"Role {role_desc} is not reachable from this machine — no installation "
                f"token found for role '{dest.role_id}'.  "
                "Check your ~/.config/claude-tg-relay/config.toml bindings."
            )
        }

    # ── 1b. Single-select only in v1 ─────────────────────────────────────────
    # (The relay's multi_select is for grouped messages; an async ask is
    # deliberately ungrouped — one Q-NNN is one entry.)
    # The caller simply passes options as a list.  We accept it as-is.
    opts: List[str] = list(options) if options else []

    # ── 1c. Open store — builds against resolved anchor root ─────────────────
    store = qs.open_store(workspace_dir)
    if store is None:
        # Should not happen (qs_config is not None above), but guard anyway.
        return {
            "error": (
                "Could not open the questions store for this workspace "
                "(roles.toml has a [questions] section but the store could not be "
                "constructed — check [questions].dir and [questions].anchor)."
            )
        }

    # ── 1d. Resolve queue file for this role ─────────────────────────────────
    # If a role was explicitly requested, check that role's own queue file
    # FIRST.  An explicitly requested chat-only role is refused even when the
    # destination resolved by fallback to a role that does have a queue (brd
    # §5; state.md invariant 1 — "an unresolvable role refuses here, before
    # anything is written").
    if role is not None:
        req_role_id = wc.catalog.alias_index.get(role.lower(), role)
        queue_file = store.queue_file_for_role(req_role_id)
        if queue_file is None:
            return {
                "error": (
                    f"Role '{role}' has no queue file in [questions.queue]; "
                    "it is chat-only.  To route questions here, add an entry like "
                    f"`{req_role_id} = \"for-{req_role_id}.md\"` under [questions.queue]."
                )
            }
    else:
        queue_file = store.queue_file_for_role(dest.role_id)
        if queue_file is None:
            return {
                "error": (
                    f"Default role '{dest.role_id}' has no queue file in "
                    "[questions.queue]; it is chat-only.  Add an entry like "
                    f"`{dest.role_id} = \"for-{dest.role_id}.md\"` under [questions.queue]."
                )
            }

    # ── 1e. Caps (brd D12) ───────────────────────────────────────────────────
    open_count = store.count_open()
    if open_count >= wc.qs_config.max_open:
        return {
            "error": (
                f"Too many open questions in this workspace ({open_count} >= "
                f"{wc.qs_config.max_open} max_open).  "
                "Wait for some to be answered before asking more."
            )
        }

    ws_id = store.workspace_id
    min_interval = wc.qs_config.min_interval_s
    with _rate_lock:
        last = _last_ask_time.get(ws_id, 0.0)
        elapsed = time.monotonic() - last
        if elapsed < min_interval:
            remaining = min_interval - elapsed
            return {
                "error": (
                    f"Rate limit: asks must be at least {min_interval:.0f}s apart; "
                    f"try again in {remaining:.1f}s."
                )
            }

    # ── 2. Write entry (invariant 1 — write before send) ─────────────────────
    routed_alias = dest.role_id
    tags_list: List[str] = list(tags) if tags else []
    explicit_id = (id or "").strip() or None
    try:
        # With sync = "push" this is the *claim*: the entry is composed against
        # the upstream's content and pushed before it is written here, so the
        # id is taken everywhere or nowhere (epic 46 D6).  With sync = "off" it
        # is exactly the store call it always was.
        new_entry, sync_report = qg.run(
            store,
            lambda s: s.create_entry(
                title=title,
                body=body,
                role=dest.role_id,
                options=opts,
                tags=tags_list,
                routed_to=routed_alias,
                path=queue_file,
                qid=explicit_id,
            ),
            summary=lambda e: f"ask {e.qid}",
        )
    except qs.QuestionsStoreError as exc:
        # Nothing was written — the error happened before or during the
        # atomic write.  Surface it directly so the agent can diagnose.
        return {"error": f"Could not write question entry: {exc}"}

    # Update rate-limit timestamp only after a successful write.
    with _rate_lock:
        _last_ask_time[ws_id] = time.monotonic()

    qid = new_entry.qid
    rel_path = new_entry.rel_path

    # ── 3. Resolve escalation ─────────────────────────────────────────────────
    escalate_after_sec: Optional[int] = None
    escalate_to_token: Optional[str] = None
    if wc.qs_config.escalate_after is not None:
        escalate_after_sec = int(wc.qs_config.escalate_after)
    if escalate_after_sec is not None and not dest.is_default:
        # Escalation goes to the default role.
        default_dest = roles_config.resolve_destination(wc.catalog, wc.bindings, None)
        escalate_to_token = default_dest.token
    if escalate_to_token is None:
        # Nobody to escalate to — the question is already going to the default
        # role, or the default role has no token here.  The relay takes
        # ``escalate_after_sec`` and ``escalate_to_token`` together or not at
        # all (HTTP 422 otherwise), so the delay must go when the target does.
        # Before this, every ``ask`` to a workspace's default role was written
        # to the queue and then rejected by the relay — the greenfield setup in
        # the docs never sent a message.  Found by the first live run.
        escalate_after_sec = None

    # ── 4. Build Telegram body + keyboard ────────────────────────────────────
    notes_list = list(dest.notes)
    label = _session_label(ws_id)
    body_html = _render_ask_body(
        title=title,
        body=body,
        options=opts,
        label=label,
        role_title=dest.title if not dest.is_default else None,
        notes=notes_list,
    )
    keyboard = _build_keyboard(opts)
    idempotency_key = f"ask:{ws_id}:{qid}:send"
    # Epic 57 §2: the qid is allocated client-side (step 2, write before send),
    # so the answered render can carry ``Q-NNN · session`` as an italic line
    # below the answer.  Opaque to the relay; absent on old messages → no line.
    provenance = f"{qid} · {label}"

    # ── 5. Send — relay failure returns dispatched: false with the id ─────────
    message_id: Optional[int] = None
    dispatched = False
    send_error: Optional[str] = None
    warnings: List[str] = []

    try:
        try:
            message_id = _send_async_question(
                text=body_html,
                keyboard=keyboard,
                token=dest.token,
                nudge_schedule=wc.qs_config.nudge,
                escalate_after_sec=escalate_after_sec,
                escalate_to_token=escalate_to_token,
                idempotency_key=idempotency_key,
                provenance=provenance,
            )
        except RelayError as exc:
            if not _is_ladder_rejection(exc):
                raise
            # The relay refused the *ladder*, not the question (a relay from
            # before task 46-01 caps a per-message ladder at its per-chat
            # ``nudge_max``, 3, and the stock ladder has 4 rungs).  Leaving a
            # written entry with no message helps nobody: send it with the
            # chat's own ladder and say so.
            message_id = _send_async_question(
                text=body_html,
                keyboard=keyboard,
                token=dest.token,
                nudge_schedule=None,
                escalate_after_sec=escalate_after_sec,
                escalate_to_token=escalate_to_token,
                idempotency_key=idempotency_key + ":no-ladder",
                provenance=provenance,
            )
            warnings.append(
                f"the relay rejected the nudge ladder {wc.qs_config.nudge!r} ({exc}); "
                "the question was sent with the chat's default reminders instead, which "
                "do not repeat.  Shorten [questions].nudge or raise the relay's "
                "nudge_message_max."
            )
        dispatched = True
    except Exception as exc:  # noqa: BLE001
        send_error = _send_error_text(exc, bind_hint=True)

    # ── 6. Record in index (even if send failed, for future diagnostics) ──────
    index_routing_failed = False
    if dispatched and message_id is not None:
        index_entry = qll.IndexEntry(
            workspace_id=ws_id,
            anchor=store.config.anchor,
            root=str(store.root),
            rel_path=rel_path,
            qid=qid,
            role=dest.role_id,
            created_at=_utc_now(),
            # The feed this answer will arrive on — the fingerprint, never the
            # token (epic 51 architecture §4).
            token_fp=qll.token_fingerprint(dest.token),
        )
        _idx_exc: Exception | None = None
        for _attempt in range(3):
            try:
                qll.add_message_entry(message_id, index_entry)
                _idx_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                _idx_exc = exc
                if _attempt < 2:
                    time.sleep(0.1 * (2 ** _attempt))  # 0.1 s, 0.2 s
        if _idx_exc is not None:
            # All retries exhausted — the answer for this message_id cannot be
            # routed automatically.  The queue entry and Telegram message both
            # exist; the operator must inspect the queue file to apply the answer.
            index_routing_failed = True
            logging.getLogger(__name__).warning(
                "index write failed after 3 attempts — message_id=%s qid=%s "
                "will not be routed automatically; check the queue file at %s. "
                "Error: %s",
                message_id, qid, rel_path, _idx_exc,
            )
            send_error = (
                (send_error + "; " if send_error else "")
                + f"index write failed after retries: {_idx_exc}. "
                  f"The answer for message_id={message_id} cannot be routed "
                  f"automatically — check the queue file."
            )

    # ── 7. mark_dispatched (best-effort — entry and message already exist) ────
    marker_report = None
    if dispatched and message_id is not None:
        try:
            _stamped, marker_report = qg.run(
                store,
                lambda s: s.mark_dispatched(qid, message_id, rel_path=rel_path),
                summary=f"dispatched {qid} (relay #{message_id})",
            )
        except qs.QuestionsStoreError as exc:
            # Stamp failed — notable but not fatal; entry and message still exist.
            send_error = (
                (send_error + "; " if send_error else "")
                + f"mark_dispatched failed: {exc}"
            )

    # ── 8. Return ─────────────────────────────────────────────────────────────
    pending_count = qll.count_pending()
    result: Dict[str, Any] = {
        "id": qid,
        "file": rel_path,
        "dispatched": dispatched,
        "message_id": message_id,
        "pending_answers": pending_count,
    }
    if sync_report is not None:
        # Present only when the workspace asked for git sync; a sync = "off"
        # workspace gets the result shape it always had.
        result["sync"] = sync_report.to_dict()
        if marker_report is not None and (
            marker_report.pending or marker_report.pushed != sync_report.pushed
        ):
            # The entry and its **Dispatched:** line are two commits; say so
            # only when the second fared differently from the first.
            result["sync"]["dispatch_marker"] = marker_report.to_dict()
    if warnings:
        result["warnings"] = warnings
    if index_routing_failed:
        result["index_routing_failed"] = True
    if send_error:
        result["error"] = send_error
    return result


def withdraw(
    reason: str,
    id: Optional[str] = None,  # noqa: A002 — the tool's public argument name
    message_id: Optional[int] = None,
    *,
    workspace_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Withdraw a question that has become moot (epic 46).

    Thin wrapper: the operation is ``questions_ops.withdraw``, the same function
    ``claude-questions --withdraw`` calls.  ``workspace_dir`` is keyword-only,
    as for :func:`notify`: ``None`` (the MCP tool's only form) resolves it per
    call as today; the epic driver's tick names the epic workspace when it
    withdraws a cleared alarm's notification (epic 50, task 50-14).
    """
    return qops.withdraw(
        workspace_dir if workspace_dir is not None else _resolve_workspace_dir(),
        qid=(id or "").strip() or None,
        message_id=message_id,
        reason=reason,
        by=_caller(),
        client_for=_client,
    )


def claim(count: int = 1, note: str = "") -> Dict[str, Any]:
    """Reserve the next question id(s) without asking anything (epic 46)."""
    return qops.claim(_resolve_workspace_dir(), count=count, note=note, by=_caller())


def _caller() -> str:
    """Who is acting, for the provenance line a withdrawal or a claim leaves.

    The session id (shortened) when Claude Code exports one to its MCP
    servers; otherwise just "agent".  Never anything secret.
    """
    session = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    return f"agent · session {session[:8]}" if session else "agent"


def notify(
    text: str,
    role: Optional[str] = None,
    ack: bool = True,
    *,
    workspace_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Send an async notification to a human role.

    Parameters
    ----------
    text:
        The notification text (plain prose; HTML will be escaped before send).
    role:
        Target role alias.  ``None`` → workspace default role.
    ack:
        When ``True`` (the default), sends as ``kind=question`` with a single
        ``[ Acknowledge ]`` button so the nudge ladder has something to chase
        (invariant 10 / brd D7).  The message is recorded in the routing index
        with no ``qid`` — no queue file is involved, and the Telegram render is
        the relay's own (epic 57: the webhook edits eagerly; the listener makes
        no chat edit at all).  No ``provenance`` is sent: there is no Q-NNN.

        When ``False``, sends as ``kind=notification`` (fire-and-forget) and
        records nothing.  Idle-session notifications are byte-identical to the
        pre-epic behaviour (invariant 9).
    workspace_dir:
        Keyword-only.  The workspace whose ``roles.toml`` and ``[questions]``
        section to use.  ``None`` (the default, and the MCP tool's only form)
        resolves it per call as today: ``CLAUDE_PROJECT_DIR`` → ``PWD`` →
        cwd.  The epic driver's tick passes the epic workspace (epic 50,
        architecture §16.4); note that ``roles_config.find_roles_file`` still
        prefers ``CLAUDE_PROJECT_DIR`` when it is set, so a caller naming a
        workspace runs without it.

    Returns
    -------
    dict with keys:
        dispatched  — ``True`` when the relay call succeeded
        message_id  — relay message id (``None`` when ``dispatched=False``)
        error       — present only when something went wrong
    """
    if workspace_dir is None:
        workspace_dir = _resolve_workspace_dir()
    wc = _load_workspace(workspace_dir)

    # For notify we only need a token — [questions] section is not required.
    if wc.catalog is None:
        return {
            "dispatched": False,
            "message_id": None,
            "error": (
                "This workspace has no role catalog (roles.toml missing or no "
                "`default` key).  Cannot resolve a destination token."
            ),
        }

    dest = roles_config.resolve_destination(wc.catalog, wc.bindings, role)
    if dest.token is None:
        role_desc = f"@{role}" if role else "the default role"
        return {
            "dispatched": False,
            "message_id": None,
            "error": (
                f"Role {role_desc} is not reachable from this machine — "
                f"no installation token found for role '{dest.role_id}'."
            ),
        }

    ws_id = wc.catalog.workspace_id
    body_html = _render_notify_body(text, _session_label(ws_id), ack)

    idempotency_key = f"notify:{ws_id}:{time.time_ns()}:send"

    if ack:
        # kind=question with one Acknowledge button — nudges apply (brd D7)
        nudge_schedule: Optional[str] = None
        if wc.qs_config is not None:
            nudge_schedule = wc.qs_config.nudge
        message_id: Optional[int] = None
        dispatched = False
        send_error: Optional[str] = None
        try:
            message_id = _send_notification(
                text=body_html,
                keyboard=_ACK_BUTTON,
                token=dest.token,
                nudge_schedule=nudge_schedule,
                kind="question",
                idempotency_key=idempotency_key,
            )
            dispatched = True
        except Exception as exc:  # noqa: BLE001
            send_error = _send_error_text(exc)

        # Record in index (no qid — no queue file, and the relay owns the chat)
        if dispatched and message_id is not None:
            _notify_store = qs.open_store(workspace_dir) if wc.qs_config is not None else None
            index_entry = qll.IndexEntry(
                workspace_id=ws_id,
                anchor=(wc.qs_config.anchor if wc.qs_config is not None else "repo"),
                root=(str(_notify_store.root) if _notify_store is not None else ""),
                rel_path="",
                qid=None,   # ack-notification — no queue file involved
                role=dest.role_id,
                created_at=_utc_now(),
                token_fp=qll.token_fingerprint(dest.token),
            )
            try:
                qll.add_message_entry(message_id, index_entry)
            except Exception as exc:  # noqa: BLE001
                send_error = (
                    (send_error + "; " if send_error else "")
                    + f"index write failed: {exc}"
                )

        result: Dict[str, Any] = {"dispatched": dispatched, "message_id": message_id}
        if send_error:
            result["error"] = send_error
        return result

    else:
        # ack=False: plain notification, fire-and-forget, no record
        message_id = None
        dispatched = False
        send_error = None
        try:
            message_id = _send_notification(
                text=body_html,
                keyboard=None,
                token=dest.token,
                nudge_schedule=None,
                kind="notification",
                idempotency_key=idempotency_key,
            )
            dispatched = True
        except Exception as exc:  # noqa: BLE001
            send_error = _send_error_text(exc)

        result = {"dispatched": dispatched, "message_id": message_id}
        if send_error:
            result["error"] = send_error
        return result
