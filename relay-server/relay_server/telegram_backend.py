"""Telegram backend protocol + implementations.

The Phase 1 ``FakeTelegramBackend`` records calls for tests. The Phase 2
``HttpTelegramBackend`` calls the real Bot API via ``httpx.AsyncClient``.
The ``TelegramBackend`` protocol is the seam.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from .callback_data import encode as encode_callback_data

logger = logging.getLogger(__name__)

# Parse mode used for *all* outbound messages. We standardize on HTML because
# the relay surfaces snippets (paths, code) where Telegram's MarkdownV2 escape
# rules would force us to backslash-escape a long list of punctuation; HTML
# only needs ``& < >`` escaping. Clients send plain text; the relay does not
# embed unescaped formatting itself, so a stray ``<`` in user text won't break
# rendering — Telegram falls back to literal display on parse errors and the
# caller has already chosen ``kind`` so we know it's user-facing.
PARSE_MODE = "HTML"


class TelegramForbidden(Exception):
    """Raised when the Bot API returns 403 (bot blocked / kicked from chat).

    The app layer catches this to auto-unbind the installation and surface a
    409 ``not_bound`` to the calling client.
    """

    def __init__(self, description: str = "") -> None:
        super().__init__(description or "telegram_forbidden")
        self.description = description


class TelegramApiError(Exception):
    """Raised on any non-403 Telegram API failure."""

    def __init__(self, status_code: int, description: str) -> None:
        super().__init__(f"telegram_api_error[{status_code}]: {description}")
        self.status_code = status_code
        self.description = description


def is_not_modified(exc: TelegramApiError) -> bool:
    """True for Telegram's "message is not modified" 400.

    Telegram raises it when an edit would be a no-op — the body already reads
    that way, or the keyboard the caller wants removed is already gone. For an
    endpoint whose contract is *make it so* rather than *change it*, that is the
    success case wearing an error's clothes. An already-untagged message being
    re-cancelled or expired is the common, correct case, not a fault.

    Matched on the description because the Bot API gives it no distinct
    ``error_code``; every "not modified" variant shares the phrase.

    Lives here beside ``TelegramApiError`` because both the HTTP routes and the
    reaper need it and the reaper cannot import ``app``.
    """
    return "not modified" in (exc.description or "").lower()


def is_not_editable(exc: TelegramApiError) -> bool:
    """True for Telegram's "message can't be edited" 400.

    Telegram refuses every edit (text and reply markup alike) of a message a
    bot sent with a reply markup that is not an inline keyboard. The relay
    sends exactly that for a question with no buttons: the ``force_reply``
    prompt of :meth:`HttpTelegramBackend.send_message`. Such a message has no
    inline keyboard to strip, so for a keyboard strip this is the success case;
    for a text edit it means the text has to be shown some other way.

    Matched on the description, like :func:`is_not_modified`.
    """
    return "message can't be edited" in (exc.description or "").lower()


def is_transient(exc: TelegramApiError) -> bool:
    """True when the call may well succeed if simply made again later.

    A transport failure (``status_code`` 0: the connection, the TLS handshake
    or the response was lost), a rate limit (429) or a Telegram server error
    (5xx). Anything else is Telegram's answer about this message (deleted, not
    editable, malformed) and repeating the call cannot change it.
    """
    return exc.status_code == 0 or exc.status_code == 429 or exc.status_code >= 500


@dataclass
class SentMessage:
    chat_id: int
    message_id: int
    text: str
    keyboard: list[list[dict[str, Any]]] | None = None
    reply_required: bool = False


@dataclass
class SentReply:
    """A reply-shaped send (epic 19-04's nudge): target + text, no keyboard."""

    chat_id: int
    message_id: int
    reply_to_message_id: int
    text: str


class TelegramBackend(Protocol):
    """Minimal surface used by the relay server."""

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, Any]]] | None,
        reply_required: bool,
        message_id: int,
        force_reply: bool = True,
    ) -> int:
        """Send a relay-tracked message; return the Telegram-side message id.

        ``reply_required`` marks the message as answerable by free text.
        ``force_reply`` controls whether Telegram shows its auto-reply prompt:
        we suppress it for idle notifications because a chat-wide ``force_reply``
        auto-targets the *newest* such message, so with several idle sessions a
        reply meant for one session threads to another. Without it the user must
        long-press→Reply, yielding an unambiguous ``reply_to``.
        """

    async def send_text(self, *, chat_id: int, text: str) -> None:
        """Send a plain text message that requires no relay tracking (e.g. /bind replies)."""

    async def send_reply(
        self, *, chat_id: int, text: str, reply_to_message_id: int
    ) -> int:
        """Send a reply-shaped message; return the Telegram-side message id.

        The one entry point that sets ``reply_to_message_id`` (brd §2.10):
        ``send_message`` has no reply-to and ``send_text`` is a bare send. Used
        by the nudge engine (19-04) — the reply-quote is the affordance that
        jumps back to the still-live original, so the nudge itself carries no
        keyboard and no relay tracking. The returned id is stored on the row it
        serves (``nudge_tg_message_id``) so the nudge can be deleted when its
        target resolves.
        """

    async def edit_message(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        text: str | None,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None: ...

    async def delete_message(
        self, *, chat_id: int, telegram_message_id: int
    ) -> None: ...

    async def edit_reply_markup(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None:
        """Replace (or strip, when ``keyboard`` is None) the inline keyboard.

        Distinct from ``edit_message`` so cancel/expiry paths can unambiguously
        request keyboard removal against the real Bot API.

        ``relay_message_id`` is the relay-side message id used to re-encode each
        button's ``callback_data`` so taps on a re-rendered keyboard still route
        back to this message. Pass None to keep the legacy value/label fallback
        (only safe when stripping the keyboard entirely).
        """

    async def answer_callback_query(
        self, *, callback_query_id: str, text: str | None = None
    ) -> None: ...


@dataclass
class FakeCall:
    method: str
    kwargs: dict[str, Any]


@dataclass
class FakeTelegramBackend:
    """Records calls; assigns monotonic telegram_message_ids."""

    calls: list[FakeCall] = field(default_factory=list)
    sent: list[SentMessage] = field(default_factory=list)
    # Reply-shaped sends (nudges) recorded separately: they carry a target the
    # ordinary ``sent`` shape has no room for, and the reaper tests assert on
    # both the target and the text.
    replies: list[SentReply] = field(default_factory=list)
    # Telegram message ids sent with the ``force_reply`` prompt (no buttons, a
    # typed answer wanted). The real Bot API refuses every edit of those with
    # "message can't be edited"; the fake does the same so no test can pass on
    # an edit the chat would never show.
    uneditable: set[int] = field(default_factory=set)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1000))

    def _refuse_edit_of_force_reply(self, telegram_message_id: int) -> None:
        if telegram_message_id in self.uneditable:
            raise TelegramApiError(400, "Bad Request: message can't be edited")

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, Any]]] | None,
        reply_required: bool,
        message_id: int,
        force_reply: bool = True,
    ) -> int:
        tg_id = next(self._ids)
        self.calls.append(
            FakeCall(
                "send_message",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "keyboard": keyboard,
                    "reply_required": reply_required,
                    "message_id": message_id,
                    "force_reply": force_reply,
                },
            )
        )
        self.sent.append(
            SentMessage(
                chat_id=chat_id,
                message_id=tg_id,
                text=text,
                keyboard=keyboard,
                reply_required=reply_required,
            )
        )
        # Mirrors HttpTelegramBackend.send_message: no buttons + a typed answer
        # wanted = the force_reply prompt.
        if not keyboard and reply_required and force_reply:
            self.uneditable.add(tg_id)
        return tg_id

    async def send_text(self, *, chat_id: int, text: str) -> None:
        self.calls.append(
            FakeCall("send_text", {"chat_id": chat_id, "text": text})
        )

    async def send_reply(
        self, *, chat_id: int, text: str, reply_to_message_id: int
    ) -> int:
        tg_id = next(self._ids)
        self.calls.append(
            FakeCall(
                "send_reply",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "reply_to_message_id": reply_to_message_id,
                },
            )
        )
        self.replies.append(
            SentReply(
                chat_id=chat_id,
                message_id=tg_id,
                reply_to_message_id=reply_to_message_id,
                text=text,
            )
        )
        return tg_id

    async def edit_message(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        text: str | None,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None:
        self.calls.append(
            FakeCall(
                "edit_message",
                {
                    "chat_id": chat_id,
                    "telegram_message_id": telegram_message_id,
                    "text": text,
                    "keyboard": keyboard,
                    "relay_message_id": relay_message_id,
                },
            )
        )
        self._refuse_edit_of_force_reply(telegram_message_id)

    async def delete_message(
        self, *, chat_id: int, telegram_message_id: int
    ) -> None:
        self.calls.append(
            FakeCall(
                "delete_message",
                {
                    "chat_id": chat_id,
                    "telegram_message_id": telegram_message_id,
                },
            )
        )

    async def edit_reply_markup(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None:
        self.calls.append(
            FakeCall(
                "edit_reply_markup",
                {
                    "chat_id": chat_id,
                    "telegram_message_id": telegram_message_id,
                    "keyboard": keyboard,
                    "relay_message_id": relay_message_id,
                },
            )
        )
        self._refuse_edit_of_force_reply(telegram_message_id)

    async def answer_callback_query(
        self, *, callback_query_id: str, text: str | None = None
    ) -> None:
        self.calls.append(
            FakeCall(
                "answer_callback_query",
                {"callback_query_id": callback_query_id, "text": text},
            )
        )


# ---- Real HTTP backend -----------------------------------------------------

_TELEGRAM_BASE = "https://api.telegram.org"


def _inline_keyboard_payload(
    keyboard: list[list[dict[str, Any]]] | None,
    *,
    message_id: int | None,
) -> dict[str, Any] | None:
    """Convert the relay's `[[{label,value},...]]` shape into Telegram's
    `inline_keyboard` form, populating ``callback_data`` with the encoded
    routing token. Returns None for an empty/missing keyboard so callers can
    pass it through directly.

    When ``message_id`` is None we fall back to using the option ``value`` as
    callback_data — only used by ``edit_message``/``edit_reply_markup`` when
    the caller didn't supply the original message_id (Phase 1 path; Phase 2
    edits keep buttons unchanged in practice).
    """
    if not keyboard:
        return None
    rows: list[list[dict[str, Any]]] = []
    for row_idx, row in enumerate(keyboard):
        out_row: list[dict[str, Any]] = []
        for opt_idx, btn in enumerate(row):
            label = btn["label"]
            value = btn.get("value", "")
            if message_id is not None:
                # Flatten (row, col) into a single sequential option index in
                # row-major order — matches how the daemon's old code laid
                # out keyboards and how clients read replies back.
                flat_idx = sum(len(r) for r in keyboard[:row_idx]) + opt_idx
                cb = encode_callback_data(message_id, flat_idx)
            else:
                cb = value or label
            out_row.append({"text": label, "callback_data": cb})
        rows.append(out_row)
    return {"inline_keyboard": rows}


class HttpTelegramBackend:
    """Talks to the real Telegram Bot API via ``httpx.AsyncClient``.

    Thread-safety: a single client instance per app process is fine — httpx's
    AsyncClient is safe for concurrent use.
    """

    def __init__(
        self,
        bot_token: str,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = _TELEGRAM_BASE,
        timeout: float = 15.0,
    ) -> None:
        self._bot_token = bot_token
        self._base = f"{base_url.rstrip('/')}/bot{bot_token}"
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # Pauses before each retry of a call whose connection could not be opened.
    # Only that failure is retried: the request never left this host, so even a
    # ``sendMessage`` cannot be duplicated by a retry. A failure after the
    # request went out (read timeout, dropped response) stays one-shot — it may
    # have been delivered. Live row 10593: a TLS handshake to api.telegram.org
    # failed once and cost a closed question its tag edit.
    # ``ConnectTimeout`` is deliberately not retried: each attempt already spent
    # the full client timeout (15 s), and three would outlast the hook client's
    # 35 s read timeout on the relay, whose own retry could then duplicate a
    # message. A refused or reset connection fails fast, so retrying it costs
    # about the pauses below.
    # TODO(phase-3?): retry 5xx and 429 responses with backoff as well.
    _CONNECT_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base}/{method}"
        # Strip None values — Telegram rejects null for some fields.
        clean = {k: v for k, v in payload.items() if v is not None}
        delays = iter(self._CONNECT_RETRY_DELAYS)
        while True:
            try:
                r = await self._client.post(url, json=clean)
                break
            except httpx.ConnectError as exc:
                delay = next(delays, None)
                if delay is None:
                    logger.exception(
                        "telegram transport error: %s %s: %s",
                        method,
                        type(exc).__name__,
                        exc,
                    )
                    raise TelegramApiError(
                        0, f"transport: {type(exc).__name__}: {exc}"
                    ) from exc
                logger.warning(
                    "telegram connect failed: %s %s: %s (retrying in %.1fs)",
                    method,
                    type(exc).__name__,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
            except httpx.HTTPError as exc:
                logger.exception(
                    "telegram transport error: %s %s: %s",
                    method,
                    type(exc).__name__,
                    exc,
                )
                raise TelegramApiError(
                    0, f"transport: {type(exc).__name__}: {exc}"
                ) from exc

        # Telegram returns 200 with ``ok: false`` for app-level errors, and
        # 403 / 4xx for transport-level ones. Handle both.
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            raise TelegramApiError(r.status_code, r.text[:200])

        if r.status_code == 403 or (
            not body.get("ok") and body.get("error_code") == 403
        ):
            desc = body.get("description", "forbidden")
            logger.warning("telegram forbidden: %s %s", method, desc)
            raise TelegramForbidden(desc)

        if not body.get("ok"):
            raise TelegramApiError(
                body.get("error_code", r.status_code),
                body.get("description", "unknown"),
            )
        return body.get("result", {})

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, Any]]] | None,
        reply_required: bool,
        message_id: int,
        force_reply: bool = True,
    ) -> int:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": PARSE_MODE,
        }
        markup = _inline_keyboard_payload(keyboard, message_id=message_id)
        if markup is not None:
            # Trade-off: when both a keyboard and reply_required are set, we
            # send only the inline keyboard (Telegram's reply_markup is a
            # single field). The webhook fallback path in `_handle_update`
            # compensates: a plain message from the bound user in a chat with
            # an open question is attributed to that question even without
            # the force_reply prompt.
            payload["reply_markup"] = markup
        elif reply_required and force_reply:
            # No buttons + need free-text answer → force_reply prompt.
            # Suppressed for idle notifications (force_reply=False): a chat-wide
            # force_reply auto-targets the newest such message, mis-threading
            # replies across concurrently idle sessions.
            payload["reply_markup"] = {"force_reply": True, "selective": False}
        result = await self._call("sendMessage", payload)
        return int(result["message_id"])

    async def send_text(self, *, chat_id: int, text: str) -> None:
        """Send a plain text reply (no relay tracking)."""
        await self._call(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "parse_mode": PARSE_MODE},
        )

    async def send_reply(
        self, *, chat_id: int, text: str, reply_to_message_id: int
    ) -> int:
        """Send a message quoting ``reply_to_message_id``; return its id.

        ``allow_sending_without_reply`` is on: if the target message has been
        deleted out from under us the nudge still lands (losing only its quote),
        which is preferable to a send that fails every tick until the row's TTL
        finally expires it.
        """
        result = await self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": PARSE_MODE,
                "reply_parameters": {
                    "message_id": reply_to_message_id,
                    "allow_sending_without_reply": True,
                },
            },
        )
        return int(result["message_id"])

    async def edit_message(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        text: str | None,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None:
        if text is not None:
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "message_id": telegram_message_id,
                "text": text,
                "parse_mode": PARSE_MODE,
            }
            markup = _inline_keyboard_payload(
                keyboard, message_id=relay_message_id
            )
            if markup is not None:
                payload["reply_markup"] = markup
            # editMessageText with no ``reply_markup`` removes any existing
            # inline keyboard — that's how group finalization strips buttons.
            await self._call("editMessageText", payload)
        elif keyboard is not None:
            await self.edit_reply_markup(
                chat_id=chat_id,
                telegram_message_id=telegram_message_id,
                keyboard=keyboard,
                relay_message_id=relay_message_id,
            )

    async def edit_reply_markup(
        self,
        *,
        chat_id: int,
        telegram_message_id: int,
        keyboard: list[list[dict[str, Any]]] | None,
        relay_message_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": telegram_message_id,
        }
        markup = _inline_keyboard_payload(keyboard, message_id=relay_message_id)
        if markup is not None:
            payload["reply_markup"] = markup
        await self._call("editMessageReplyMarkup", payload)

    async def delete_message(
        self, *, chat_id: int, telegram_message_id: int
    ) -> None:
        await self._call(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": telegram_message_id},
        )

    async def answer_callback_query(
        self, *, callback_query_id: str, text: str | None = None
    ) -> None:
        await self._call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )

    async def set_webhook(self, url: str) -> None:
        """Install the webhook URL on the bot. Called at app startup."""
        await self._call(
            "setWebhook",
            {"url": url, "allowed_updates": ["message", "callback_query"]},
        )
