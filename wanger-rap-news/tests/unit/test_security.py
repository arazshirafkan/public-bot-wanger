"""Secrets never reach a log line or an exception message (spec §9 Security). No network: the
Bot API client runs against an httpx transport that fails like a broken connection."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from wanger_rapnews.core.logging_setup import JsonFormatter, Redactor, TextFormatter
from wanger_rapnews.core.telegram_client import TelegramClient, TelegramError

TOKEN = "123456789:" + "S" * 35  # the shape of a token, not a real one
DB_URL = "postgresql://wanger:hunter2-secret@db.example:5432/rap"
WEBHOOK_SECRET = "webhook-secret-0123456789"


def _log_line(formatter: logging.Formatter, message: str, **extra: object) -> str:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    logger = logging.getLogger(f"test.redact.{id(formatter)}")
    logger.handlers[:] = [handler]
    logger.propagate = False
    try:
        raise RuntimeError(f"connect to {DB_URL} failed")
    except RuntimeError:
        logger.warning(message, extra=extra, exc_info=True)
    return stream.getvalue()


@pytest.mark.parametrize("kind", [JsonFormatter, TextFormatter])
def test_logs_hide_tokens_passwords_and_secrets(
    kind: Callable[[Redactor], logging.Formatter],
) -> None:
    redact = Redactor([TOKEN, DB_URL, WEBHOOK_SECRET])
    line = _log_line(
        kind(redact),
        f"GET https://api.telegram.org/bot{TOKEN}/getMe",
        url=DB_URL,
        header=WEBHOOK_SECRET,
    )
    assert TOKEN not in line and "hunter2-secret" not in line and WEBHOOK_SECRET not in line
    assert "[REDACTED" in line


def test_an_unknown_token_or_url_password_is_still_hidden() -> None:
    redact = Redactor([])  # not listed: the patterns catch them
    text = redact(f"bot{TOKEN} and postgresql://u:p4ss-word@h/db")
    assert TOKEN not in text and "p4ss-word" not in text


async def test_client_errors_never_contain_the_token() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as http:
        client = TelegramClient(SecretStr(TOKEN), http)
        with pytest.raises(TelegramError) as info:
            await client.call("getMe", idempotent=True)
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
