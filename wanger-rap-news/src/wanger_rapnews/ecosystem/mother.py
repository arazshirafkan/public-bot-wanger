"""The connection point to the Wanger ecosystem's "mother bot" (Phase 6, docs/DECISIONS.md D-50).

The spec asks only for a connection point or a simple interface. It is one-way: this bot tells
the mother bot what it published; the mother bot never sends this bot an order (nothing here
listens, nothing it answers is acted on).

* ``MotherBotPort``: ``enabled`` and ``deliver(events)``. ``NullMotherBot`` (the default: nothing
  set) does nothing; ``WebhookMotherBot`` POSTs a JSON batch to ``WANGER_RAPNEWS_MOTHER_URL``
  (https only, no redirects, no proxy from the environment, a timeout), signed with
  ``WANGER_RAPNEWS_MOTHER_SECRET``: ``X-Wanger-Signature: sha256=<hex HMAC-SHA256(secret,
  "<X-Wanger-Timestamp>." + body)>``. The receiver recomputes it over the raw body, compares in
  constant time and refuses a timestamp older than a few minutes.
* ``MotherFeed`` (the scheduler step ``mother``): the rows of ``published_posts`` and
  ``corrections`` after its cursor, once they are ``settle_seconds`` old, as events v1:
  ``news.published``, ``news.copied``, ``news.corrected``, ``daily.published``. Only what the
  channels show (texts as published, an edit's or a note's text, public links) — never a token, a
  review card, a held item or anything else only the admins see.
  At least once: the cursor moves only after a 2xx, so a batch can come twice — every event has a
  stable ``id`` for the receiver to drop repeats. A failed delivery waits ``backoff_seconds``,
  doubled each time up to ``max_backoff_seconds``; the admins hear of it once. The first run
  starts at that moment: history is never pushed."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from wanger_rapnews import __version__
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import MotherConfig
from wanger_rapnews.enums import SendKind
from wanger_rapnews.ports import Clock
from wanger_rapnews.publishing.fit import visible_text
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Channel, Correction, PublishedPost, TelegramPost

log = logging.getLogger("wanger_rapnews.mother")

STATE_KEY = "mother.feed"
EVENTS_VERSION = 1
BOT = "wanger-rap-news"
SIGNATURE_HEADER = "X-Wanger-Signature"
TIMESTAMP_HEADER = "X-Wanger-Timestamp"
#: the admins hear of failed deliveries once, at this many in a row
TELL_AFTER = 3
MAX_TEXT = 4096
KIND_EVENT = {
    SendKind.POST.value: "news.published",
    SendKind.ARTICLE.value: "news.published",
    SendKind.ROUTED.value: "news.copied",
    SendKind.DAILY.value: "daily.published",
}


@dataclass(frozen=True, slots=True)
class Delivery:
    ok: bool
    status: int | None = None
    error: str | None = None
    #: seconds the receiver asked to wait (``Retry-After``)
    retry_after: float | None = None


class MotherBotPort(Protocol):
    @property
    def enabled(self) -> bool: ...

    async def deliver(self, events: Sequence[dict[str, Any]]) -> Delivery: ...


class NullMotherBot:
    """No mother bot set: nothing is sent, nothing is read."""

    @property
    def enabled(self) -> bool:
        return False

    async def deliver(self, events: Sequence[dict[str, Any]]) -> Delivery:
        return Delivery(ok=True)


def signature(secret: bytes, timestamp: str, body: bytes) -> str:
    return (
        "sha256=" + hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    )


def batch_body(events: Sequence[dict[str, Any]], sent_at: datetime) -> bytes:
    envelope = {
        "bot": BOT,
        "version": EVENTS_VERSION,
        "sent_at": sent_at.isoformat(),
        "events": list(events),
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


class WebhookMotherBot:
    def __init__(
        self, url: str, secret: str, client: httpx.AsyncClient, clock: Clock, timeout: float
    ) -> None:
        if not url.startswith("https://"):
            raise ValueError("the mother bot's URL must be https://")
        self._url = url
        self._secret = secret.encode()
        self._client = client
        self._clock = clock
        self._timeout = timeout

    @staticmethod
    def client() -> httpx.AsyncClient:
        """No proxy or certificate settings from the environment, no redirects."""
        return httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": f"{BOT}/{__version__}"},
        )

    @property
    def enabled(self) -> bool:
        return True

    async def deliver(self, events: Sequence[dict[str, Any]]) -> Delivery:
        now = self._clock.now()
        body = batch_body(events, now)
        timestamp = str(int(now.timestamp()))
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: signature(self._secret, timestamp, body),
        }
        try:
            response = await self._client.post(
                self._url,
                content=body,
                headers=headers,
                timeout=self._timeout,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            return Delivery(ok=False, error=type(exc).__name__)  # never the URL: it is a secret
        if 200 <= response.status_code < 300:
            return Delivery(ok=True, status=response.status_code)
        wait = response.headers.get("retry-after", "")
        return Delivery(
            ok=False,
            status=response.status_code,
            error=f"http_{response.status_code}",
            retry_after=float(wait) if wait.isascii() and wait.isdigit() else None,
        )


class MotherFeed:
    """The scheduler step ``mother``: one batch per tick (see the module docstring)."""

    def __init__(
        self,
        db: Database,
        cfg: MotherConfig,
        clock: Clock,
        port: MotherBotPort,
        notifier: Notifier | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._port = port
        self._notifier = notifier

    async def tick(self) -> dict[str, Any] | str:
        if not self._port.enabled:
            return "off"
        now = self._clock.now()
        until = now - timedelta(seconds=self._cfg.settle_seconds)
        async with self._db.tx() as repos:
            state = dict(await repos.settings.get(STATE_KEY, {}) or {})
            if not state:  # the first run: from now on, never the history
                state = {"sent": [until.isoformat(), 0], "corrections": [until.isoformat(), 0]}
                await repos.settings.set(STATE_KEY, state, now)
                return {"started": True}
            retry_at = state.get("retry_at")
            if retry_at and now < datetime.fromisoformat(str(retry_at)):
                return "backoff"
            sent_cursor = _cursor(state.get("sent"))
            fix_cursor = _cursor(state.get("corrections"))
            limit = self._cfg.batch_size
            rows = await repos.feed.sent_after(sent_cursor, until, limit)
            fixes = await repos.feed.corrections_after(fix_cursor, until, limit)
            post_ids = [r.telegram_post_id for r in rows if r.telegram_post_id] + [
                f.telegram_post_id for f in fixes if f.telegram_post_id
            ]
            article_ids = [r.article_id for r in rows if r.article_id] + [
                f.article_id for f in fixes if f.article_id
            ]
            posts = await repos.feed.posts(post_ids)
            articles = await repos.feed.articles(article_ids)
            chats = await repos.feed.channels(
                [r.destination_chat_id for r in rows]
                + [f.destination_chat_id for f in fixes if f.destination_chat_id is not None]
            )
        if not rows and not fixes:
            return {"events": 0}
        events = _events(rows, fixes, posts, articles, chats)
        result = await self._port.deliver(events) if events else Delivery(ok=True)
        async with self._db.tx() as repos:
            state = dict(await repos.settings.get(STATE_KEY, {}) or {})
            if result.ok:
                if rows:
                    last = rows[-1]
                    assert last.published_at is not None  # sent_after's condition
                    state["sent"] = [last.published_at.isoformat(), last.id]
                if fixes:
                    state["corrections"] = [fixes[-1].updated_at.isoformat(), fixes[-1].id]
                state.update(failures=0, retry_at=None)
                await repos.logs.add("mother_delivered", now, events=len(events))
            else:
                failures = int(state.get("failures") or 0) + 1
                delay = min(
                    self._cfg.max_backoff_seconds,
                    max(
                        self._cfg.backoff_seconds * 2 ** min(failures - 1, 20),
                        result.retry_after or 0,
                    ),
                )
                state.update(
                    failures=failures, retry_at=(now + timedelta(seconds=delay)).isoformat()
                )
                await repos.logs.add(
                    "mother_failed",
                    now,
                    level="warning",
                    status=result.status,
                    error=result.error,
                    failures=failures,
                    retry_in=int(delay),
                )
            await repos.settings.set(STATE_KEY, state, now)
        if not result.ok and state.get("failures") == TELL_AFTER and self._notifier is not None:
            await self._notifier.send(
                "⚠️ «بات مادر» رویدادها را نمی‌پذیرد "
                f"({result.error or 'error'}). ربات دوباره امتحان می‌کند؛ نشانی و کلید "
                "WANGER_RAPNEWS_MOTHER_URL / _SECRET را بررسی کنید.",
                everyone=True,
            )
        return {"events": len(events), "ok": result.ok, "status": result.status}


def _cursor(raw: Any) -> tuple[datetime, int] | None:
    if not isinstance(raw, list) or len(raw) != 2:
        return None
    try:
        return datetime.fromisoformat(str(raw[0])), int(raw[1])
    except (TypeError, ValueError):
        return None


def _events(
    rows: Sequence[PublishedPost],
    fixes: Sequence[Correction],
    posts: dict[uuid.UUID, TelegramPost],
    articles: dict[uuid.UUID, Article],
    chats: dict[int, Channel],
) -> list[dict[str, Any]]:
    """One event per item × channel (an album or a long post is several rows: one event with
    all their message ids), one per correction."""
    events: dict[str, dict[str, Any]] = {}
    for row in rows:
        kind = KIND_EVENT.get(row.kind)
        if kind is None:
            continue
        ref = _ref(row.telegram_post_id, row.article_id)
        if kind == "daily.published":
            event_id = row.idempotency_key.rsplit(":", 1)[0]  # daily:<chat>:<local date>
        else:
            event_id = f"{kind}:{ref}:{row.destination_chat_id}"
        ids = [int(m) for m in row.destination_message_ids or []]
        event = events.get(event_id)
        if event is not None:
            event["message_ids"] = sorted(set(event["message_ids"]) | set(ids))
            continue
        assert row.published_at is not None
        channel = chats.get(row.destination_chat_id)
        event = {
            "id": event_id,
            "type": kind,
            "at": row.published_at.isoformat(),
            "channel": _channel(row.destination_chat_id, channel),
            "message_ids": ids,
            "link": _link(channel, ids),
            "html": (row.text or "")[:MAX_TEXT],
            "text": visible_text(row.text or "")[:MAX_TEXT],
        }
        if kind != "daily.published":
            event["item"] = _item(row.telegram_post_id, row.article_id, posts, articles)
        events[event_id] = event
    for fix in fixes:
        channel = chats.get(fix.destination_chat_id) if fix.destination_chat_id else None
        event_id = f"news.corrected:{fix.id}"
        events[event_id] = {
            "id": event_id,
            "type": "news.corrected",
            "at": fix.updated_at.isoformat(),
            "correction": {"kind": fix.kind, "status": fix.status},
            # the admin's text is what the channel now shows (an edit or a note), else nothing
            "text": (fix.text or "")[:MAX_TEXT] if fix.kind in ("edit", "note") else "",
            "channel": _channel(fix.destination_chat_id, channel)
            if fix.destination_chat_id is not None
            else None,
            "item": _item(fix.telegram_post_id, fix.article_id, posts, articles),
        }
    return list(events.values())


def _ref(post_id: uuid.UUID | None, article_id: uuid.UUID | None) -> str:
    if post_id is not None:
        return f"p:{post_id}"
    if article_id is not None:
        return f"a:{article_id}"
    return "-"


def _channel(chat_id: int, channel: Channel | None) -> dict[str, Any]:
    return {
        "chat_id": chat_id,
        "username": channel.username if channel else None,
        "title": channel.title if channel else None,
    }


def _link(channel: Channel | None, ids: list[int]) -> str | None:
    if channel is None or not channel.username or not ids:
        return None
    return f"https://t.me/{channel.username}/{min(ids)}"


def _item(
    post_id: uuid.UUID | None,
    article_id: uuid.UUID | None,
    posts: dict[uuid.UUID, TelegramPost],
    articles: dict[uuid.UUID, Article],
) -> dict[str, Any] | None:
    if post_id is not None and post_id in posts:
        post = posts[post_id]
        return {
            "kind": "post",
            "id": str(post.id),
            "scene": post.scene,
            "verification": post.verification,
            "breaking": post.breaking_at is not None,
            "withdrawn": post.withdrawn_at is not None,
            "source": {
                "channel": f"@{post.chat_username}" if post.chat_username else None,
                "url": post.source_message_url,
            },
        }
    if article_id is not None and article_id in articles:
        article = articles[article_id]
        return {
            "kind": "article",
            "id": str(article.id),
            "scene": article.scene,
            "verification": article.verification,
            "breaking": article.breaking_at is not None,
            "withdrawn": article.withdrawn_at is not None,
            "title": article.title,
            "source": {"site": article.site_name, "url": article.url},
        }
    return None
