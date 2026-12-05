"""A group-chat button token opens the one Mini App it was minted for.

Telegram allows ``web_app`` buttons only in private chats, so a group gets a
plain URL button with an HMAC token in its query string, and every member who
taps it holds that token.  These tests pin the token to the API behind the
button: a ``/review`` link must not reach ``/api/config``, whose PUT rewrites
``allowed_users``.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette

from open_shrimp.config import Config, ContextConfig, ReviewConfig, TelegramConfig
from open_shrimp.config_app.api import create_config_routes
from open_shrimp.mini_app import make_web_app_button
from open_shrimp.review.auth import (
    AuthError,
    authenticate,
    generate_auth_token,
    validate_token_param,
)

BOT_TOKEN = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
USER_ID = 111222333
CHAT_ID = -1001234567890


def _button_token(path: str) -> str:
    button = make_web_app_button(
        "Open",
        "https://shrimp.example",
        path,
        chat_id=CHAT_ID,
        user_id=USER_ID,
        bot_token=BOT_TOKEN,
        is_private_chat=False,
    )
    assert button is not None and button.url is not None
    return parse_qs(urlparse(button.url).query)["token"][0]


@pytest.mark.parametrize(
    ("path", "app"),
    [
        ("/app/?chat_id=1", "review"),
        ("/pdf/?path=%2Ftmp%2Fa.pdf", "preview"),
        ("/preview/?path=%2Ftmp%2Fa.md", "preview"),
        ("/terminal/?type=task&id=7", "terminal"),
        ("/vnc/?context=default", "vnc"),
        ("/upload/?id=abc", "upload"),
        ("/secret/?id=abc", "secret"),
    ],
)
@pytest.mark.asyncio
async def test_a_button_token_opens_the_api_behind_its_own_button(
    path: str, app: str
) -> None:
    header = f"tg-token {_button_token(path)}"
    assert await authenticate(header, BOT_TOKEN, [USER_ID], app=app) == USER_ID


@pytest.mark.asyncio
async def test_a_review_token_is_refused_by_another_app() -> None:
    header = f"tg-token {_button_token('/app/?chat_id=1')}"
    with pytest.raises(AuthError) as exc_info:
        await authenticate(header, BOT_TOKEN, [USER_ID], app="terminal")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_rewriting_the_app_breaks_the_signature() -> None:
    user, chat, _app, expiry, sig = generate_auth_token(
        USER_ID, CHAT_ID, "review", BOT_TOKEN
    ).split(":")
    forged = ":".join([user, chat, "config", expiry, sig])
    with pytest.raises(AuthError) as exc_info:
        await authenticate(f"tg-token {forged}", BOT_TOKEN, [USER_ID], app="config")
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_an_api_with_no_group_button_refuses_every_token() -> None:
    token = generate_auth_token(USER_ID, CHAT_ID, "config", BOT_TOKEN)
    with pytest.raises(AuthError):
        await authenticate(f"tg-token {token}", BOT_TOKEN, [USER_ID], app=None)
    with pytest.raises(AuthError):
        await validate_token_param(token, BOT_TOKEN, [USER_ID], app=None)


@pytest.mark.asyncio
async def test_a_group_review_link_cannot_read_or_write_the_config(tmp_path) -> None:
    config = Config(
        telegram=TelegramConfig(token=BOT_TOKEN),
        allowed_users=[USER_ID],
        contexts={
            "default": ContextConfig(
                directory=str(tmp_path),
                description="Test context",
                model="claude-sonnet-4-6",
                allowed_tools=[],
            ),
        },
        default_context="default",
        review=ReviewConfig(host="127.0.0.1", port=8080),
    )
    app = Starlette(routes=create_config_routes())
    app.state.config = config
    headers = {"Authorization": f"tg-token {_button_token('/app/?chat_id=1')}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        read = await client.get("/api/config", headers=headers)
        write = await client.put(
            "/api/config", headers=headers, json={"allowed_users": [USER_ID, 42]}
        )
    assert read.status_code == 403
    assert write.status_code == 403
