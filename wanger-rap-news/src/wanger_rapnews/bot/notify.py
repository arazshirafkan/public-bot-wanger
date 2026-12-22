"""Messages to the admins (review cards, warnings). Best effort: a failed notice is logged and
never fails the work that caused it."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import utf16_len
from wanger_rapnews.ports import BotApi

log = logging.getLogger("wanger_rapnews.notify")

#: Telegram refuses a message over 4096 characters (counted after the HTML is parsed): a longer
#: reply (a long /sources or /terms list) is sent in parts, split between two lines, so every
#: part keeps its own tags whole. Counted on the HTML source (UTF-16), which is never shorter.
REPLY_PART_LIMIT = 4000


def split_reply(text: str, limit: int = REPLY_PART_LIMIT) -> list[str]:
    """``text`` in parts of at most ``limit`` UTF-16 units, cut only between lines (a single
    longer line stays one part). Our replies never open a tag on one line and close it on
    another, so each part is valid HTML."""
    if utf16_len(text) <= limit:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        length = utf16_len(line) + 1
        if current and size + length > limit:
            parts.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += length
    if current:
        parts.append("\n".join(current))
    return [part for part in parts if part.strip()] or [text]


class Notifier:
    def __init__(self, api: BotApi | None, admin_ids: Sequence[int], mode: str = "owner") -> None:
        self._api = api
        self._admins = list(admin_ids)
        self._mode = mode

    @property
    def admins(self) -> list[int]:
        return list(self._admins)

    async def send(
        self,
        text: str,
        *,
        everyone: bool = False,
        keyboard: dict[str, Any] | None = None,
    ) -> list[tuple[int, int]]:
        """HTML ``text`` (escape every dynamic value). Returns (chat id, message id) sent."""
        if self._api is None or not self._admins:
            return []
        targets = self._admins if everyone or self._mode == "admins" else self._admins[:1]
        sent: list[tuple[int, int]] = []
        for chat_id in targets:
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
            if keyboard is not None:
                payload["reply_markup"] = keyboard
            try:
                result = await self._api.call("sendMessage", payload)
                if isinstance(result, dict) and "message_id" in result:
                    sent.append((chat_id, int(result["message_id"])))
            except TelegramError as exc:
                log.warning("notice_failed", extra={"chat_id": chat_id, "error": str(exc)})
        return sent

    async def reply(self, chat_id: int, text: str, **extra: Any) -> int | None:
        """A reply in a private chat (commands). A long one goes in parts (``split_reply``);
        the keyboard, if any, is on the last part. Returns the last part's message id."""
        if self._api is None:
            return None
        parts = split_reply(text)
        message_id: int | None = None
        for index, part in enumerate(parts):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": part,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                **(extra if index == len(parts) - 1 else {}),
            }
            try:
                result = await self._api.call("sendMessage", payload)
            except TelegramError as exc:
                log.warning("reply_failed", extra={"chat_id": chat_id, "error": str(exc)})
                return None
            message_id = int(result["message_id"]) if isinstance(result, dict) else None
        return message_id
