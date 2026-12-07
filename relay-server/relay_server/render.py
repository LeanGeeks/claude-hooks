"""Message-body rendering — the one place the ``#unanswered`` tag exists.

Two rules, and everything here follows from them (epic 19, brd §4.2):

1. **``payload_json["text"]`` is the canonical body and is always untagged.**
   Every writer keeps it current — including ``PATCH /v1/messages/{id}``, which
   persists the client's text rather than only forwarding it to Telegram.
2. **One ``render_body``, called by every send and every edit.** No call site
   decides tagging for itself, so the tag cannot double under a retry, cannot
   survive a cancel, and cannot be authored by a client.

A message carries the trailing tag iff it is ``open``, its ``kind`` is *not*
``notification``, and it actually awaits a human (``reply_required``, or a
keyboard, or a ``group_id``) — see :func:`awaits_human`. An **answered** row
with its answer in hand instead renders the compose: the untagged body, a blank
line, the ``✅``/``✍️`` answer line and an optional italic provenance line,
all derived at render time and never persisted (epic 57, architecture §2).

This lives in its own module rather than in ``app.py`` because ``reaper.py``
renders too, and ``app.py`` already imports ``reaper`` (importing back would be
a cycle). ``app.py`` re-exports these names, so call sites read the same.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping

# The tag itself. Plain text on its own trailing line — Telegram does not
# linkify a hashtag inside <pre>/<code>, and the relay sends HTML parse mode
# with code blocks in the body (brd §2.3). Kept as one constant so brd §2.4's
# fallback (a more distinctive tag, e.g. "#unanswered_cc") stays a one-line
# change.
TAG = "#unanswered"
TAG_LINE = "\n\n" + TAG

# Telegram's hard cap on a message body. Bodies already approach it (long diffs,
# code blocks), so appending the tag has to be truncation-aware (brd §2.6).
TELEGRAM_TEXT_LIMIT = 4096

# How far back from the ideal cut point we are willing to look for a boundary
# that is safe to truncate at, and how many candidates we are willing to test.
_TRIM_WINDOW = 1024
_TRIM_MAX_CANDIDATES = 256

_TAG_ESC = re.escape(TAG)
# The shape render_body produces: one or more newlines, then a line holding
# nothing but the tag. Consumes the leading newlines so stripping is exact.
_TAG_LINE_RE = re.compile(r"(?:[ \t]*\r?\n)+[ \t]*" + _TAG_ESC + r"[ \t]*(?=\r?\n|\Z)")
# The same, but as the very first line of the body.
_TAG_HEAD_RE = re.compile(r"\A[ \t]*" + _TAG_ESC + r"[ \t]*(?:\r?\n)?")
# Any remaining standalone occurrence (a client that typed the tag mid-prose).
# The lookbehind keeps "##unanswered"/"x#unanswered" intact, the lookahead keeps
# a longer tag such as "#unanswered_cc" intact.
_TAG_TOKEN_RE = re.compile(r"[ \t]*(?<![\w#])" + _TAG_ESC + r"(?!\w)")

# HTML-ish tag scanner used by the truncation guard.
_HTML_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)[^>]*>")
# Longest entity we bother to protect ("&thetasym;" and friends are shorter).
_MAX_ENTITY_LEN = 12


def payload_for(row: Any) -> dict[str, Any]:
    """Decode a message row's ``payload_json`` into a dict.

    Returns ``{}`` for a missing or unreadable payload — every caller reads
    optional keys off it, so a corrupt row degrades to "no keyboard, no group"
    rather than exploding inside a webhook handler.
    """
    try:
        data = json.loads(row["payload_json"])
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def strip_tag(text: str) -> str:
    """Remove the relay's tag from a body, wherever it sits.

    Makes rendering idempotent: a retried PATCH, a client echoing the text we
    rendered back at us, or a client that typed the tag itself all converge on
    the same canonical, untagged body.
    """
    if not text:
        return text or ""
    if TAG not in text:
        return text
    out = _TAG_LINE_RE.sub("", text)
    out = _TAG_HEAD_RE.sub("", out)
    return _TAG_TOKEN_RE.sub("", out)


def awaits_human(payload: Mapping[str, Any], state: str) -> bool:
    """True when this message is an agent blocked on a person.

    ``state == 'open'`` **and** ``kind != 'notification'`` **and** (a free-text
    answer is required, or there are buttons, or it belongs to a question group).

    The ``kind`` clause is load-bearing, not redundant (brd §4.1, invariant 7):
    ``notification_hook`` sends idle-session messages with ``reply_required=True``
    whenever reply-from-Telegram is on, so a predicate keyed on
    ``reply_required`` alone would tag every idle session — and, once the nudge
    engine lands, ping about it at 09:00. ``#unanswered`` means *an agent is
    blocked on you*, not *a session finished*. Do not simplify this.
    """
    if state != "open":
        return False
    if payload.get("kind") == "notification":
        return False
    return bool(
        payload.get("reply_required")
        or payload.get("keyboard")
        or payload.get("group_id")
    )


def is_force_reply_row(row: Any) -> bool:
    """True when the row's Telegram message went out under the force_reply prompt.

    Mirrors the send-time markup decision exactly
    (:meth:`telegram_backend.HttpTelegramBackend.send_message`): the prompt is
    attached iff the message carries **no** inline keyboard, a free-text answer
    is required, and the kind is not the idle notification (whose prompt the
    create path suppresses — a chat-wide force_reply mis-threads replies).
    The Bot API refuses every edit of such a message
    (:func:`telegram_backend.is_not_editable`), so a terminal render for one
    cannot be edited into the chat and has to be sent as a reply instead
    (epic 57, 57-08).

    Knowable from the row alone, before any Telegram call: the payload records
    ``keyboard`` (null/absent for this class), ``reply_required`` and ``kind`` —
    there is no ``force_reply`` payload key.
    """
    payload = payload_for(row)
    return (
        not payload.get("keyboard")
        and bool(payload.get("reply_required"))
        and payload.get("kind") != "notification"
    )


# ---- The answered render (epic 57, architecture §2) ------------------------
#
# The markers baked into an answered body. They are the relay's one definition
# of the mark: app.py's keyboard highlighting uses the same constants so a
# selected button and the finalized answer line read as the same glyph, and the
# (retiring) client finalizers mirror them byte for byte.

_SELECTED_PREFIX = "✅ "
_REPLY_PREFIX = "✍️ "
_ANSWER_SEP = "\n\n"
_ELLIPSIS = "…"


def _esc(s: str) -> str:
    """Escape text baked into a message body.

    All outbound text is sent with ``parse_mode=HTML`` (see
    telegram_backend.PARSE_MODE), so a stray ``<``/``>``/``&`` in an answer or
    a provenance string would make the edit fail as malformed HTML.
    """
    return html.escape(s or "", quote=False)


def _row_answer(row: Any) -> dict[str, Any] | None:
    """Decode a message row's ``answer_json``, or ``None`` when it holds none.

    A missing column, an empty value, or unreadable JSON all degrade to
    ``None`` so a corrupt row renders as a plain body rather than exploding
    inside a render — the same contract :func:`payload_for` sets for
    ``payload_json``.
    """
    if "answer_json" not in row.keys():
        return None
    raw = row["answer_json"]
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _answer_marker_and_text(answer: Mapping[str, Any]) -> tuple[str, str]:
    """The marker and the raw (still unescaped) text of the answer line.

    ``✅ <label>`` for a button tap, ``✅ <labels>`` comma-joined for a
    finalized multi-select, ``✍️ <text>`` for anything else — typed replies
    arrive with ``via`` of ``reply``, ``nudge_reply`` or ``fallback``, and an
    unknown ``via`` degrades to the typed shape so a future field can never
    crash a render. ``answer_json`` may carry extra keys (the ``escalated``
    marker, ``option_idx``, ``value``); they are not rendered here.
    """
    via = answer.get("via")
    if via == "button_multi":
        labels = answer.get("labels") or []
        return _SELECTED_PREFIX, ", ".join(str(label) for label in labels)
    if via == "button":
        return _SELECTED_PREFIX, str(answer.get("label") or "")
    return _REPLY_PREFIX, str(answer.get("text") or "")


def _clip_escaped(text: str, room: int) -> str:
    """Hard-clip already-escaped ``text`` to ``room`` characters, ellipsised.

    Only reached when the whole answer line cannot fit (review 57-03,
    Issue 1). A cut that would land inside an entity (``&amp`` with no ``;``
    in sight) is backed off to before the ``&`` — the same rule
    :func:`_html_safe_prefix` applies to body cuts — because a dangling
    entity is exactly the malformed HTML Telegram rejects the whole edit for.
    """
    cut = text[:room].rstrip()
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:] and len(cut) - amp <= _MAX_ENTITY_LEN:
        cut = cut[:amp].rstrip()
    return cut + _ELLIPSIS


def _compose_answered(
    payload: Mapping[str, Any], body: str, answer: Mapping[str, Any]
) -> str:
    """The answered-state render: body, blank line, answer line, provenance.

    A pure function of the row (architecture §2): everything below the body is
    derived from ``payload`` + ``answer`` at render time and never written
    back into ``payload["text"]``, so re-rendering a terminal row is
    byte-identical — no double ``✅``, however often the sweep retries.

    The answer yields room first (brd §2.6): a typed answer longer than the
    body can absorb is clipped with an ellipsis so the suffix fits inside
    Telegram's cap. Escaping can only grow the text and the suffix is measured
    again by :func:`_with_suffix`, so an entity-heavy answer just buys the body
    a smaller cut.

    When even that is not enough — the *escaped* suffix at or over the cap on
    its own, which measuring the raw length cannot see — the give-up order is
    brd D2's hierarchy: the answer line is required and the marker is never
    dropped; the provenance is decoration and is dropped whole first; then the
    answer itself clips hard in escaped space (never splitting an entity,
    floored above zero so the arithmetic can never hand :func:`_with_suffix`
    a non-positive limit again — review 57-03, Issue 1).
    """
    marker, raw = _answer_marker_and_text(answer)
    provenance = payload.get("provenance")
    prov_line = ""
    if isinstance(provenance, str) and provenance.strip():
        prov_line = _ANSWER_SEP + "<i>" + _esc(provenance) + "</i>"
    # Measured on the raw length, as it always was: this clip decides the
    # renders that fit today, and they must stay byte-identical. The tiers
    # below catch the escaped overflow this arithmetic cannot see.
    room = (
        TELEGRAM_TEXT_LIMIT
        - len(_ANSWER_SEP)
        - len(marker)
        - len(_ELLIPSIS)
        - len(prov_line)
        - len(body)
    )
    if 0 <= room < len(raw):
        raw = raw[:room].rstrip() + _ELLIPSIS
    answer_line = _esc(marker + raw)
    suffix = _ANSWER_SEP + answer_line + prov_line
    rendered = _with_suffix(body, suffix)
    # `rendered != body` alone is not a complete detector: the *trim* path of
    # `_with_suffix` (`body[:cut].rstrip() + suffix`) can coincide with the
    # body when the body's own tail already equals the suffix — a successful,
    # in-cap render that must ship as-is, not a silent drop (review 57-03,
    # pass 2, Issue 1). Only the append fallback — `_safe_cut` finds no cut at
    # all, so `_with_suffix` returns the bare body verbatim — moves on to the
    # tiers below. (`rendered != body` short-circuits: the fitting common path
    # never re-runs `_safe_cut`.)
    if (
        rendered != body
        or _safe_cut(body, TELEGRAM_TEXT_LIMIT - len(suffix)) is not None
    ):
        return rendered
    # The genuine append fallback: the escaped suffix cannot fit even beside
    # the whole body and the body has no safe cut to yield room. Give back
    # decoration before substance, never the marker itself.
    if prov_line:
        rendered = _with_suffix(body, _ANSWER_SEP + answer_line)
        if rendered != body:
            return rendered
    answer_text = _esc(raw)
    room = (
        TELEGRAM_TEXT_LIMIT
        - len(_ANSWER_SEP)
        - len(marker)
        - len(_ELLIPSIS)
        - len(body)
    )
    if len(answer_text) > room:
        answer_text = _clip_escaped(answer_text, max(room, 1))
    line = _ANSWER_SEP + marker + answer_text
    rendered = _with_suffix(body, line)
    # A body with no safe cut of its own still renders the marker line:
    # shipping an over-cap message fails loudly at the Telegram call, while
    # returning the bare body would silently erase the answer — the same
    # trade the tag path makes when it cannot trim.
    return rendered if rendered != body else body + line


def render_body(
    payload: Mapping[str, Any], state: str, *, answer: Mapping[str, Any] | None = None
) -> str:
    """Render the body Telegram should display for ``payload`` in ``state``.

    Takes a payload dict and a state rather than a row: the create path has no
    usable row yet (it inserts ``telegram_message_id = 0`` and sends *before*
    the id is known), and terminal paths want to pass the state they are
    transitioning *to* rather than re-read a row that still says ``open``.

    ``answer`` is the decoded ``answer_json`` of an answered row; callers
    without an answer in hand (create, PATCH-of-record, expiry, cancel) omit
    it and get the historical behaviour unchanged — including an answered row
    rendered *without* its answer (PATCH-of-record must not stack a second
    ``✅`` line onto the stub an old listener persisted, invariant 4).
    """
    body = strip_tag(str(payload.get("text") or ""))
    if state == "answered" and answer is not None:
        return _compose_answered(payload, body, answer)
    if not awaits_human(payload, state):
        return body
    return _with_tag(body)


def render_body_row(row: Any) -> str:
    """``render_body`` for a message row — read the row *after* any state flip.

    The row carries its own ``answer_json``, so an answered row renders the
    full compose (body + answer line + provenance); rows in any other state
    render exactly as before.
    """
    return render_body(payload_for(row), row["state"], answer=_row_answer(row))


# ---- Length guard (brd §2.6) ----------------------------------------------


def _with_suffix(body: str, suffix: str) -> str:
    """Append ``suffix`` if it fits, trimming the body only where that is safe.

    Order of preference: suffix appended whole → body trimmed at a boundary
    that cannot split an HTML entity or land inside a tag, then suffixed → no
    suffix at all. Sending a body Telegram rejects is never an option, and
    neither is emitting HTML that would fail to parse.
    """
    if len(body) + len(suffix) <= TELEGRAM_TEXT_LIMIT:
        return body + suffix
    cut = _safe_cut(body, TELEGRAM_TEXT_LIMIT - len(suffix))
    if cut is None:
        return body
    return body[:cut].rstrip() + suffix


def _with_tag(body: str) -> str:
    """Append the tag if it fits, trimming the body only where that is safe."""
    return _with_suffix(body, TAG_LINE)


def _safe_cut(body: str, limit: int) -> int | None:
    """Largest index ``<= limit`` where ``body`` may be cut, or None.

    Prefers a line break, then any whitespace, and only accepts a cut whose
    prefix is still well-formed HTML (see :func:`_html_safe_prefix`).
    """
    if limit <= 0:
        return None
    floor = max(0, limit - _TRIM_WINDOW)
    for boundary in ("\n", " \t\n"):
        checked = 0
        for idx in range(min(limit, len(body)), floor, -1):
            if body[idx - 1] not in boundary:
                continue
            checked += 1
            if checked > _TRIM_MAX_CANDIDATES:
                break
            if _html_safe_prefix(body[:idx]):
                return idx
    return None


def _html_safe_prefix(prefix: str) -> bool:
    """True if ``prefix`` can stand alone as HTML in a Telegram message.

    Rejects a cut that lands inside a tag (``<b`` with no ``>``), inside an
    entity (``&am``), or between an opening tag and its close (``<pre>`` with no
    ``</pre>``) — all three make Telegram reject the whole edit with
    "can't parse entities", which would be a worse outcome than no tag.
    """
    if prefix.rfind("<") > prefix.rfind(">"):
        return False
    amp = prefix.rfind("&")
    if amp != -1 and len(prefix) - amp <= _MAX_ENTITY_LEN and ";" not in prefix[amp:]:
        return False
    stack: list[str] = []
    for match in _HTML_TAG_RE.finditer(prefix):
        closing, name = match.group(1), match.group(2).lower()
        if closing:
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        else:
            stack.append(name)
    return not stack
