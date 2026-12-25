"""Test doubles: an in-memory Bot API that enforces Telegram's documented limits (text 4096 and
caption 1024 counted after entity parsing, sendMediaGroup 2–10 items and its type rules, valid
HTML), a settable clock, a no-wait throttle and builders for update payloads. No network."""

from __future__ import annotations

import copy
import itertools
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from xml.sax.saxutils import escape

import httpx

from wanger_rapnews.core.telegram_client import (
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_rapnews.sources.ssrf import StaticResolver

BOT_ID = 777000111
BOT_USERNAME = "rapnews_test_bot"
TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024
#: tags Telegram's HTML parse mode accepts (Bot API "Formatting options")
ALLOWED_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a",
    "code", "pre", "blockquote", "tg-emoji",
}  # fmt: skip
CAPTION_METHODS = {
    "sendPhoto", "sendVideo", "sendAnimation", "sendDocument", "sendAudio", "sendVoice",
    "copyMessage", "editMessageCaption",
}  # fmt: skip
MEDIA_METHODS = {
    "sendPhoto": "photo", "sendVideo": "video", "sendAnimation": "animation",
    "sendDocument": "document", "sendAudio": "audio", "sendVoice": "voice",
    "sendVideoNote": "video_note", "sendSticker": "sticker",
}  # fmt: skip


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class _TelegramHtml(HTMLParser):
    """Parses like Telegram: unknown or unbalanced tags are an error; returns the visible text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.text: list[str] = []
        self.error: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in ALLOWED_TAGS:
            self.error = self.error or f'unsupported start tag "{tag}"'
        if tag == "a" and not dict(attrs).get("href"):
            self.error = self.error or "a tag without href"
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.error = self.error or f'unmatched end tag "{tag}"'
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def parse_html(markup: str) -> str:
    parser = _TelegramHtml()
    parser.feed(markup)
    parser.close()
    if parser.stack and parser.error is None:
        parser.error = f'unclosed tag "{parser.stack[-1]}"'
    if parser.error:
        raise TelegramNotSent(
            f"400 can't parse entities: {parser.error}",
            code=400,
            description=f"Bad Request: can't parse entities: {parser.error}",
        )
    return "".join(parser.text)


def bad_request(description: str) -> TelegramNotSent:
    return TelegramNotSent(
        f"400 {description}", code=400, description=f"Bad Request: {description}"
    )


class FakeTelegram:
    """``BotApi`` in memory. ``fail_next(method, exc)`` queues an error for the next call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.chats: dict[int, dict[str, Any]] = {}
        self.members: dict[tuple[int, int], dict[str, Any]] = {}
        #: what each chat shows: chat id → message id → message
        self.messages: dict[int, dict[int, dict[str, Any]]] = defaultdict(dict)
        self.deleted: list[tuple[int, int]] = []
        self.failures: dict[str, list[Exception]] = defaultdict(list)
        #: D-59: failures of the next calls to one chat, whatever the method
        self.chat_failures: dict[int, list[Exception]] = defaultdict(list)
        self.updates: list[dict[str, Any]] = []
        self.webhook: dict[str, Any] = {"url": ""}
        self._ids = defaultdict(lambda: itertools.count(5001))

    # ---------------------------------------------------------------- set-up helpers
    def add_channel(
        self,
        chat_id: int,
        username: str | None = None,
        title: str = "Channel",
        *,
        bot_status: str = "administrator",
        can_post: bool = True,
    ) -> dict[str, Any]:
        chat = {"id": chat_id, "type": "channel", "title": title}
        if username:
            chat["username"] = username
        self.chats[chat_id] = chat
        member: dict[str, Any] = {"status": bot_status, "user": {"id": BOT_ID, "is_bot": True}}
        if bot_status == "administrator":
            member.update(
                can_post_messages=can_post, can_edit_messages=can_post, can_delete_messages=True
            )
        self.members[(chat_id, BOT_ID)] = member
        return chat

    def add_group(self, chat_id: int, title: str = "Group") -> None:
        self.chats[chat_id] = {"id": chat_id, "type": "supergroup", "title": title}

    def fail_next(self, method: str, exc: Exception, times: int = 1) -> None:
        self.failures[method].extend([exc] * times)

    def fail_chat(self, chat_id: int, exc: Exception, times: int = 1) -> None:
        """The next ``times`` calls to ``chat_id`` raise ``exc`` (D-59: one admin's chat)."""
        self.chat_failures[chat_id].extend([exc] * times)

    def rate_limit_next(self, method: str, retry_after: float) -> None:
        self.fail_next(method, TelegramRateLimited(retry_after, "Too Many Requests"))

    def uncertain_next(self, method: str) -> None:
        self.fail_next(method, TelegramUncertain(f"{method}: ReadTimeout"))

    # ---------------------------------------------------------------- inspection helpers
    def sent(self, chat_id: int) -> list[dict[str, Any]]:
        """Messages that exist in a chat now (in order)."""
        return [m for _, m in sorted(self.messages[chat_id].items())]

    def methods(self, chat_id: int | None = None) -> list[str]:
        """Calls that change something (reads such as getChatMember left out)."""
        return [
            method
            for method, payload in self.calls
            if not method.startswith("get")
            and (chat_id is None or payload.get("chat_id") == chat_id)
        ]

    # ---------------------------------------------------------------- the API
    async def call(
        self, method: str, payload: dict[str, Any] | None = None, *, idempotent: bool = False
    ) -> Any:
        payload = copy.deepcopy(payload or {})
        self.calls.append((method, payload))
        if self.failures[method]:
            raise self.failures[method].pop(0)
        chat = payload.get("chat_id")
        if isinstance(chat, int) and self.chat_failures.get(chat):
            raise self.chat_failures[chat].pop(0)
        handler = getattr(self, f"_m_{method}", None)
        if handler is None:
            raise NotImplementedError(f"FakeTelegram does not emulate {method}")
        return handler(payload)

    def _chat(self, ref: Any) -> dict[str, Any]:
        if isinstance(ref, str) and ref.startswith("@"):
            for chat in self.chats.values():
                if chat.get("username", "").lower() == ref[1:].lower():
                    return chat
            raise bad_request("chat not found")
        chat = self.chats.get(int(ref))
        if chat is None:
            if int(ref) > 0:  # a private chat with a user
                return {"id": int(ref), "type": "private", "first_name": "user"}
            raise bad_request("chat not found")
        return chat

    def _new_message(self, chat_id: int, **fields: Any) -> dict[str, Any]:
        chat = self._chat(chat_id)
        member = self.members.get((chat["id"], BOT_ID))
        if chat["type"] == "channel" and (
            member is None
            or member["status"] not in ("administrator", "creator")
            or not member.get("can_post_messages", member["status"] == "creator")
        ):
            raise bad_request("need administrator rights in the channel chat")
        message_id = next(self._ids[chat["id"]])
        message = {"message_id": message_id, "date": 1_767_000_000, "chat": chat, **fields}
        self.messages[chat["id"]][message_id] = message
        return message

    @staticmethod
    def _visible(payload: dict[str, Any], key: str, limit: int) -> str:
        raw = payload.get(key) or ""
        text = parse_html(raw) if payload.get("parse_mode") == "HTML" else raw
        if utf16_len(text) > limit:
            what = "message is too long" if key == "text" else "message caption is too long"
            raise bad_request(what)
        return text

    def _m_getMe(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": BOT_ID, "is_bot": True, "first_name": "Rap News", "username": BOT_USERNAME}

    def _m_getChat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return dict(self._chat(payload["chat_id"]))

    def _m_getChatMember(self, payload: dict[str, Any]) -> dict[str, Any]:
        chat = self._chat(payload["chat_id"])
        member = self.members.get((chat["id"], int(payload["user_id"])))
        if member is None:
            return {"status": "left", "user": {"id": payload["user_id"]}}
        return dict(member)

    def _m_sendMessage(self, payload: dict[str, Any]) -> dict[str, Any]:
        text = self._visible(payload, "text", TEXT_LIMIT)
        if not text.strip():
            raise bad_request("message text is empty")
        return self._new_message(
            payload["chat_id"], text=text, html=payload.get("text"),
            reply_to=(payload.get("reply_parameters") or {}).get("message_id"),
            reply_markup=payload.get("reply_markup"),
        )  # fmt: skip

    def _send_media(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        kind = MEDIA_METHODS[method]
        caption = self._visible(payload, "caption", CAPTION_LIMIT)
        return self._new_message(
            payload["chat_id"], media={"type": kind, "file_id": payload[kind]}, caption=caption,
            html=payload.get("caption"), has_spoiler=payload.get("has_spoiler", False),
        )  # fmt: skip

    def __getattr__(self, name: str) -> Any:
        method = name.removeprefix("_m_")
        if name.startswith("_m_") and method in MEDIA_METHODS:
            return lambda payload: self._send_media(method, payload)
        raise AttributeError(name)

    def _m_sendMediaGroup(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        items = payload["media"]
        if not 2 <= len(items) <= 10:
            raise bad_request("wrong number of messages in the media group (2–10)")
        kinds = {item["type"] for item in items}
        for only in ("document", "audio"):
            if only in kinds and kinds != {only}:
                raise bad_request(f"{only} can't be mixed with other media types")
        out = []
        group = f"g{len(self.calls)}"
        for item in items:
            caption = self._visible(item, "caption", CAPTION_LIMIT)
            out.append(
                self._new_message(
                    payload["chat_id"],
                    media={"type": item["type"], "file_id": item["media"]},
                    caption=caption,
                    html=item.get("caption"),
                    media_group_id=group,
                )
            )
        return out

    def _m_copyMessage(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._chat(payload["from_chat_id"])
        caption = self._visible(payload, "caption", CAPTION_LIMIT)
        message = self._new_message(
            payload["chat_id"], copied_from=(payload["from_chat_id"], payload["message_id"]),
            caption=caption, html=payload.get("caption"),
        )  # fmt: skip
        return {"message_id": message["message_id"]}

    def _m_copyMessages(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        self._chat(payload["from_chat_id"])
        ids = payload["message_ids"]
        if ids != sorted(ids):
            raise bad_request("message identifiers must be in increasing order")
        return [
            {"message_id": self._new_message(
                payload["chat_id"], copied_from=(payload["from_chat_id"], mid),
                caption="" if payload.get("remove_caption") else None,
            )["message_id"]}
            for mid in ids
        ]  # fmt: skip

    def _existing(self, payload: dict[str, Any]) -> dict[str, Any]:
        chat = self._chat(payload["chat_id"])
        message = self.messages[chat["id"]].get(int(payload["message_id"]))
        if message is None:
            raise bad_request("message to edit not found")
        return message

    def _m_editMessageText(self, payload: dict[str, Any]) -> dict[str, Any]:
        message = self._existing(payload)
        text = self._visible(payload, "text", TEXT_LIMIT)
        if message.get("html") == payload.get("text") and "reply_markup" not in payload:
            raise bad_request(
                "message is not modified: specified new message content and reply markup are "
                "exactly the same as a current content and reply markup of the message"
            )
        message.update(text=text, html=payload.get("text"), edited=True)
        if "reply_markup" in payload:
            message["reply_markup"] = payload["reply_markup"]
        return message

    def _m_editMessageCaption(self, payload: dict[str, Any]) -> dict[str, Any]:
        message = self._existing(payload)
        caption = self._visible(payload, "caption", CAPTION_LIMIT)
        if message.get("html") == payload.get("caption"):
            raise bad_request("message is not modified")
        message.update(caption=caption, html=payload.get("caption"), edited=True)
        return message

    def _m_editMessageReplyMarkup(self, payload: dict[str, Any]) -> bool:
        message = self._existing(payload)
        message["reply_markup"] = payload.get("reply_markup")
        return True

    def _m_deleteMessages(self, payload: dict[str, Any]) -> bool:
        chat = self._chat(payload["chat_id"])
        for mid in payload["message_ids"]:
            if self.messages[chat["id"]].pop(int(mid), None) is not None:
                self.deleted.append((chat["id"], int(mid)))
        return True

    def _m_answerCallbackQuery(self, payload: dict[str, Any]) -> bool:
        return True

    def _m_getUpdates(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        if self.webhook.get("url"):
            raise TelegramNotSent(
                "409 Conflict",
                code=409,
                description="Conflict: can't use getUpdates method while webhook is active; "
                "use deleteWebhook to delete the webhook first",
            )
        offset = int(payload.get("offset") or 0)
        self.updates = [u for u in self.updates if u["update_id"] >= offset]  # confirmed
        return [copy.deepcopy(u) for u in self.updates[: int(payload.get("limit") or 100)]]

    def _m_deleteWebhook(self, payload: dict[str, Any]) -> bool:
        self.webhook = {"url": ""}
        return True

    def _m_setWebhook(self, payload: dict[str, Any]) -> bool:
        self.webhook = {"url": payload["url"], "secret_token": payload.get("secret_token")}
        return True

    def _m_getWebhookInfo(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"url": self.webhook.get("url", ""), "pending_update_count": 0}


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class NoThrottle:
    def __init__(self) -> None:
        self.waits: list[tuple[int, float]] = []

    async def wait(self, chat_id: int, min_interval: float) -> None:
        self.waits.append((chat_id, min_interval))


async def no_sleep(_seconds: float) -> None:
    return None


# -------------------------------------------------------------------- update builders


class Updates:
    """Builds Bot API update payloads with increasing update ids."""

    def __init__(self) -> None:
        self._ids = itertools.count(10_001)
        self.date = 1_767_000_000

    def wrap(self, kind: str, body: dict[str, Any], update_id: int | None = None) -> dict[str, Any]:
        return {"update_id": update_id if update_id is not None else next(self._ids), kind: body}

    def post(
        self,
        chat: dict[str, Any],
        message_id: int,
        *,
        text: str | None = None,
        caption: str | None = None,
        entities: list[dict[str, Any]] | None = None,
        media: str | None = None,
        file: str | None = None,
        media_group_id: str | None = None,
        edit: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"message_id": message_id, "date": self.date, "chat": chat}
        if text is not None:
            body["text"] = text
            if entities:
                body["entities"] = entities
        if caption is not None:
            body["caption"] = caption
            if entities:
                body["caption_entities"] = entities
        if media is not None:
            ref = {"file_id": file or f"FILE_{media}_{message_id}",
                   "file_unique_id": f"U_{media}_{message_id}"}  # fmt: skip
            if media == "photo":
                body["photo"] = [
                    {**ref, "file_id": ref["file_id"] + "_s", "width": 90, "height": 90},
                    {**ref, "width": 1280, "height": 720},
                ]
            else:
                body[media] = ref
        if media_group_id is not None:
            body["media_group_id"] = media_group_id
        if edit:
            body["edit_date"] = self.date + 60
        body.update(extra)
        return self.wrap("edited_channel_post" if edit else "channel_post", body)

    def private(self, user_id: int, text: str, **extra: Any) -> dict[str, Any]:
        body = {
            "message_id": next(self._ids),
            "date": self.date,
            "chat": {"id": user_id, "type": "private", "first_name": "u"},
            "from": {"id": user_id, "is_bot": False, "first_name": "u"},
            "text": text,
            **extra,
        }
        return self.wrap("message", body)

    def callback(self, user_id: int, data: str, message: dict[str, Any]) -> dict[str, Any]:
        body = {
            "id": f"cb{next(self._ids)}",
            "from": {"id": user_id, "is_bot": False, "first_name": "u"},
            "data": data,
            "message": {
                "message_id": message["message_id"],
                "date": self.date,
                "chat": message["chat"],
                "text": message.get("text", ""),
            },
        }
        return self.wrap("callback_query", body)


# -------------------------------------------------------------------- Phase 2: public web


class FakeWeb:
    """Public web sites for the collector tests, served through ``httpx.MockTransport`` (no
    network). Every name resolves to one public address; the pinned request carries the name
    in its Host header. ``etag`` pages answer a matching If-None-Match with 304."""

    PUBLIC_IP = "93.184.216.34"

    def __init__(self) -> None:
        self.pages: dict[tuple[str, str], tuple[int, bytes, dict[str, str]]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.dns: dict[str, list[str]] = {}

    @staticmethod
    def _key(url: str) -> tuple[str, str]:
        parsed = httpx.URL(url)
        path = parsed.raw_path.decode("ascii") or "/"
        return parsed.netloc.decode("ascii"), path

    def add(
        self,
        url: str,
        body: str | bytes,
        *,
        status: int = 200,
        content_type: str = "text/html; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        values = {"content-type": content_type, **(headers or {})}
        self.pages[self._key(url)] = (status, data, values)

    def remove(self, url: str) -> None:
        self.pages.pop(self._key(url), None)

    def resolver(self) -> StaticResolver:
        return StaticResolver(self.dns, default=[self.PUBLIC_IP])

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", request.url.host)
        path = request.url.raw_path.decode("ascii")
        self.requests.append((host, path, dict(request.headers)))
        page = self.pages.get((host, path))
        if page is None:
            return httpx.Response(404, stream=httpx.ByteStream(b"not found"))
        status, body, headers = page
        etag = headers.get("etag")
        if etag and request.headers.get("if-none-match") == etag:
            return httpx.Response(304, headers={"etag": etag}, stream=httpx.ByteStream(b""))
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    def hits(self, url: str) -> int:
        host, path = self._key(url)
        return sum(1 for h, p, _ in self.requests if h == host and p == path)


def rss(
    *items: dict[str, str], title: str = "Rap Feed", link: str = "https://news.example/"
) -> str:
    """A small RSS 2.0 document; each item: title, link, description, guid, pubDate."""
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<rss version="2.0"><channel>',
        f"<title>{title}</title><link>{link}</link><description>feed</description>",
    ]
    for item in items:
        fields = "".join(
            f"<{key}>{escape(value)}</{key}>" for key, value in item.items() if value is not None
        )
        parts.append(f"<item>{fields}</item>")
    parts.append("</channel></rss>")
    return "".join(parts)
