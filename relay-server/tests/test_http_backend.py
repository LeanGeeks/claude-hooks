"""Unit tests for HttpTelegramBackend using httpx.MockTransport.

These don't touch the network — we route every request through a callback
that asserts URL/body shape and returns canned Telegram-shaped JSON.
"""

from __future__ import annotations

import json

import httpx
import pytest

from relay_server.telegram_backend import (
    HttpTelegramBackend,
    TelegramApiError,
    TelegramForbidden,
)

BOT_TOKEN = "TEST:TOKEN"


def _make_backend(handler) -> HttpTelegramBackend:
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    return HttpTelegramBackend(BOT_TOKEN, client=client)


@pytest.mark.asyncio
async def test_send_message_happy_path() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 555}}
        )

    backend = _make_backend(handler)
    try:
        tg_id = await backend.send_message(
            chat_id=42,
            text="hello",
            keyboard=[[{"label": "Yes", "value": "y"}]],
            reply_required=False,
            message_id=7,
        )
    finally:
        await backend.aclose()
    assert tg_id == 555
    assert captured["url"].endswith(f"/bot{BOT_TOKEN}/sendMessage")
    assert captured["body"]["chat_id"] == 42
    assert captured["body"]["text"] == "hello"
    assert captured["body"]["parse_mode"] == "HTML"
    markup = captured["body"]["reply_markup"]
    assert "inline_keyboard" in markup
    btn = markup["inline_keyboard"][0][0]
    assert btn["text"] == "Yes"
    # callback_data encodes the message_id + option index.
    assert btn["callback_data"] == "m:7:o:0"


@pytest.mark.asyncio
async def test_send_message_force_reply_when_no_keyboard() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}}
        )

    backend = _make_backend(handler)
    try:
        await backend.send_message(
            chat_id=1,
            text="?",
            keyboard=None,
            reply_required=True,
            message_id=2,
        )
    finally:
        await backend.aclose()
    assert captured["body"]["reply_markup"] == {
        "force_reply": True,
        "selective": False,
    }


@pytest.mark.asyncio
async def test_no_force_reply_prompt_when_suppressed() -> None:
    """force_reply=False (idle notifications) sends no reply_markup even though
    the message is reply_required — the chat-wide prompt would mis-thread across
    concurrently idle sessions."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}}
        )

    backend = _make_backend(handler)
    try:
        await backend.send_message(
            chat_id=1,
            text="idle",
            keyboard=None,
            reply_required=True,
            message_id=2,
            force_reply=False,
        )
    finally:
        await backend.aclose()
    assert "reply_markup" not in captured["body"]


@pytest.mark.asyncio
async def test_forbidden_response_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: bot was blocked by the user",
            },
        )

    backend = _make_backend(handler)
    try:
        with pytest.raises(TelegramForbidden) as exc:
            await backend.send_message(
                chat_id=1,
                text="x",
                keyboard=None,
                reply_required=False,
                message_id=1,
            )
        assert "blocked" in exc.value.description.lower()
    finally:
        await backend.aclose()


@pytest.mark.asyncio
async def test_400_response_raises_api_error_with_description() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: chat not found",
            },
        )

    backend = _make_backend(handler)
    try:
        with pytest.raises(TelegramApiError) as exc:
            await backend.send_message(
                chat_id=1,
                text="x",
                keyboard=None,
                reply_required=False,
                message_id=1,
            )
        assert exc.value.status_code == 400
        assert exc.value.description == "Bad Request: chat not found"
    finally:
        await backend.aclose()


@pytest.mark.asyncio
async def test_set_webhook_payload_shape() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": True})

    backend = _make_backend(handler)
    try:
        await backend.set_webhook("https://example.test/telegram/webhook/sek")
    finally:
        await backend.aclose()
    assert captured["url"].endswith(f"/bot{BOT_TOKEN}/setWebhook")
    assert captured["body"]["url"] == "https://example.test/telegram/webhook/sek"
    assert captured["body"]["allowed_updates"] == ["message", "callback_query"]


@pytest.mark.asyncio
async def test_send_reply_quotes_the_target() -> None:
    """The nudge send (19-04) is a plain sendMessage with reply_parameters.

    ``allow_sending_without_reply`` is deliberate: a target deleted out from
    under us must not turn into a send that fails on every tick.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 777}}
        )

    backend = _make_backend(handler)
    try:
        tg_id = await backend.send_reply(
            chat_id=42, text="\u23f3 still waiting", reply_to_message_id=1234
        )
    finally:
        await backend.aclose()

    assert tg_id == 777
    assert captured["url"].endswith(f"/bot{BOT_TOKEN}/sendMessage")
    body = captured["body"]
    assert body["chat_id"] == 42
    assert body["parse_mode"] == "HTML"
    assert body["reply_parameters"] == {
        "message_id": 1234,
        "allow_sending_without_reply": True,
    }
    # A nudge never carries a keyboard — the buttons live on the original.
    assert "reply_markup" not in body


# ---- Connection failures (live row 10593) ----------------------------------
#
# A TLS handshake to api.telegram.org failed once and a closed question kept its
# ``#unanswered`` tag. A call whose connection could not be opened never reached
# Telegram, so it is retried; a failure after the request went out is not.


def _no_wait(backend: HttpTelegramBackend) -> HttpTelegramBackend:
    backend._CONNECT_RETRY_DELAYS = (0.0, 0.0)
    return backend


@pytest.mark.asyncio
async def test_connect_error_is_retried_until_the_call_lands() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectError("handshake failed", request=request)
        return httpx.Response(200, json={"ok": True, "result": True})

    backend = _no_wait(_make_backend(handler))
    try:
        await backend.edit_message(
            chat_id=1, telegram_message_id=2, text="body", keyboard=None
        )
    finally:
        await backend.aclose()
    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_connect_error_gives_up_after_the_retries() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError("handshake failed", request=request)

    backend = _no_wait(_make_backend(handler))
    try:
        with pytest.raises(TelegramApiError) as info:
            await backend.edit_message(
                chat_id=1, telegram_message_id=2, text="body", keyboard=None
            )
    finally:
        await backend.aclose()
    assert len(attempts) == 3
    # The exception's class is named: a bare ConnectError stringifies to "".
    assert "ConnectError" in info.value.description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_type",
    # ReadTimeout: may follow a delivered sendMessage; a retry could post the
    # question twice. ConnectTimeout: each attempt already took the full client
    # timeout, and retries would outlast the hook client's wait on the relay.
    [httpx.ReadTimeout, httpx.ConnectTimeout],
)
async def test_timeouts_are_not_retried(exc_type) -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise exc_type("no response", request=request)

    backend = _no_wait(_make_backend(handler))
    try:
        with pytest.raises(TelegramApiError):
            await backend.send_message(
                chat_id=1,
                text="?",
                keyboard=[[{"label": "Yes", "value": "y"}]],
                reply_required=False,
                message_id=7,
            )
    finally:
        await backend.aclose()
    assert len(attempts) == 1
