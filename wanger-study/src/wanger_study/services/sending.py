"""One HTML text → one chat, in as many messages as it needs. Never repeats what may be out."""

from __future__ import annotations

from typing import Any

from wanger_study.core.telegram.client import TelegramNotSent, TelegramUncertain
from wanger_study.core.telegram_html import split_html
from wanger_study.ports import BotApi


async def send_html(
    bot: BotApi,
    chat: int | str,
    text: str,
    *,
    limit: int = 4096,
    link_preview: bool = False,
    reply_to: int | None = None,
    keyboard: list[list[dict[str, Any]]] | None = None,
) -> list[int]:
    """The message ids. ``reply_to``: a deleted post must not stop its answer."""
    ids: list[int] = []
    chunks = split_html(text, limit)
    for number, chunk in enumerate(chunks, 1):
        payload: dict[str, Any] = {
            "chat_id": chat,
            "text": chunk,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": not link_preview},
        }
        if ids:
            payload["reply_parameters"] = {"message_id": ids[0]}
        elif reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        if keyboard and number == len(chunks):
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            result = await bot.call("sendMessage", payload)
        except TelegramNotSent as exc:
            if ids:  # part of it is out: a retry would repeat it
                raise TelegramUncertain(f"partially sent ({len(ids)} parts): {exc}") from exc
            raise
        ids.append(int(result["message_id"]))
    return ids
