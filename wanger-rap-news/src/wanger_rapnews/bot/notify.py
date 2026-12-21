"""Messages to the admins (review cards, warnings). Best effort: a failed notice is logged and
never fails the work that caused it."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.ports import BotApi

log = logging.getLogger("wanger_rapnews.notify")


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
        """A reply in a private chat (commands)."""
        if self._api is None:
            return None
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
            **extra,
        }
        try:
            result = await self._api.call("sendMessage", payload)
        except TelegramError as exc:
            log.warning("reply_failed", extra={"chat_id": chat_id, "error": str(exc)})
            return None
        return int(result["message_id"]) if isinstance(result, dict) else None
