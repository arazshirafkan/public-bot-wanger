"""The daily brief «🎤 Wanger Persian Rap Daily» (spec §11 Phase 5, docs/DECISIONS.md D-44).

Once a day in every destination channel, at ``daily.time`` in the channel's time zone
(languages.yaml ``timezone``): the news the channel published since its last brief (at most
``daily.window_hours``), one line per event — the most important first — each with its headline
as published, its «📌» status (the item's own line, raised only by a second independent origin:
D-35) and its source (golden rule 4), linked to the channel's own message. No AI and nothing new
is written (golden rule 2); a withdrawn item (``/correct … delete``) is never listed.

Sent through claim → send → record under ``daily:<chat>:<local date>``: never twice a day,
whichever process (the server or the GitHub Actions fallback) gets there first. Fewer than
``daily.min_items`` news: no brief that day.

D-60: the copies a channel showed (routed channels, D-47) are its news too: a routed channel gets
its own brief in its language (``daily.routed``), each line the copy's headline as that channel
shows it and linked to the copy's own message; a main channel that also takes copies lists them.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_rapnews.config.models import AppConfig, LanguagePack
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.destinations import (
    Destination,
    active_destinations,
    destination_for,
    routed_destinations,
)
from wanger_rapnews.enums import Mode, SendKind, SendStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.claims import raised
from wanger_rapnews.processing.digest import (
    BriefLine,
    date_text,
    first_line,
    message_link,
    number,
    pick,
)
from wanger_rapnews.publishing.compose import (
    admin_correction,
    article_parts,
    article_site,
    status_icons,
    status_label,
)
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.publishing.fit import visible_len
from wanger_rapnews.publishing.planner import SendOp
from wanger_rapnews.publishing.publisher import PAUSED_KEY, PublishService
from wanger_rapnews.publishing.render import DailyLine, Renderer
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Event, RouteCopy, TelegramPost
from wanger_rapnews.storage.repositories import Repos
from wanger_rapnews.workers.errors import Deferred

log = logging.getLogger("wanger_rapnews.daily")

#: /settings daily on|off
DAILY_ENABLED_KEY = "daily.enabled"
#: {"<chat id>": "<local date>"}: today's brief was decided (sent, or too few news)
DAILY_DONE_KEY = "daily.done"
#: Telegram's limit of one text message
TEXT_LIMIT = 4096


def brief_key(chat_id: int, day: str) -> str:
    """The send key of a channel's brief of one local day: never twice a day."""
    return f"daily:{chat_id}:{day}:0"


@dataclass(frozen=True, slots=True)
class Brief:
    language: str
    chat_id: int
    day: str  # the channel's local date (ISO)
    text: str | None  # None: too few news
    items: int


def post_headline(post: TelegramPost, limit: int) -> str:
    """The headline as the channel shows it: the admin's corrected one, the AI's, or the first
    line of the published text (COPY: the source's own words)."""
    corrected = admin_correction(post)
    if corrected is not None and corrected[0]:
        return first_line(corrected[0], limit)
    output = post.ai_output or {}
    ai = Mode(post.mode_used or Mode.COPY.value).uses_ai and bool(output.get("text"))
    if ai and str(output.get("headline") or "").strip():
        return first_line(str(output["headline"]), limit)
    if corrected is not None:
        return first_line(corrected[1], limit)
    if ai:
        return first_line(str(output["text"]), limit)
    return first_line(post_text(post), limit)


def copy_headline(
    copy: RouteCopy, item: TelegramPost | Article, pack: LanguagePack, limit: int
) -> str:
    """D-60: a copy's headline as its channel shows it — a translated copy's own (the AI text
    that copy published: nothing new is written), else the news' own as the main channel shows
    it."""
    if copy.translated:
        shown = copy.text or {}
        return first_line(str(shown.get("headline") or shown.get("text") or ""), limit)
    if isinstance(item, TelegramPost):
        return post_headline(item, limit)
    return first_line(article_parts(item, pack)[0], limit)


def item_source(item: TelegramPost | Article, sources: dict[int, Any]) -> str:
    """D-60: where the news came from, as the main lines write it (golden rule 4)."""
    if isinstance(item, TelegramPost):
        channel = sources.get(item.chat_id)
        username = item.chat_username or (channel.username if channel else None)
        return f"@{username}" if username else (channel.title if channel else "") or "-"
    return article_site(item)


def brief_status(
    item: TelegramPost | Article, event: Event | None, pack: LanguagePack, icons: bool
) -> str:
    """The item's own line, raised only when its event's line has a second origin (D-35);
    never «متناقض» (a conflict goes to the admins)."""
    value = raised(
        item.verification,
        event.verification if event is not None else None,
        event.origin_count if event is not None else 0,
    )
    return status_label(value.value, pack, icons=icons)


class DailyBriefService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        renderer: Renderer,
        publisher: PublishService,
        clock: Clock,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._renderer = renderer
        self._publisher = publisher
        self._clock = clock

    # ---------------------------------------------------------------- the scheduler's step
    async def tick(self) -> dict[str, str]:
        """Every channel whose local time passed ``daily.time`` and has no brief today."""
        cfg = self._cfg.pipeline.daily
        if not cfg.enabled:
            return {"off": "config"}
        if not self._publisher.can_send:  # D-59: a claim here would lose today's brief
            return {"off": "no_bot_token"}
        async with self._db.tx() as repos:
            if not await repos.settings.get(DAILY_ENABLED_KEY, True):
                return {"off": "settings"}
            if await repos.settings.get(PAUSED_KEY, False):
                return {"off": "paused"}
            targets = await active_destinations(repos, self._cfg)
            if cfg.routed:  # D-60: routed channels, a brief of their copies
                targets += await routed_destinations(repos, self._cfg)
            done = dict(await repos.settings.get(DAILY_DONE_KEY, {}) or {})
        now = self._clock.now()
        out: dict[str, str] = {}
        for target in targets:
            day, due = self._due(target, now)
            if not due or done.get(str(target.channel.chat_id)) == day:
                continue
            out[target.language] = await self._send(target, now)
        return out

    def _due(self, target: Destination, now: datetime) -> tuple[str, bool]:
        pack = self._cfg.languages.pack(target.language)
        local = now.astimezone(ZoneInfo(pack.timezone))
        return local.date().isoformat(), local.strftime("%H:%M") >= self._cfg.pipeline.daily.time

    # ---------------------------------------------------------------- the admins' /daily
    async def preview(self, language: str | None, chat: ChatRef | None = None) -> Brief | str:
        async with self._db.tx() as repos:
            target = (
                await self._routed(repos, chat)
                if chat is not None
                else await destination_for(repos, self._cfg, language)
            )
        if target is None:
            return (
                "این کانال قاعدهٔ مسیر فعالی ندارد (/routes)."
                if chat is not None
                else "این زبان هنوز کانال مقصد ندارد."
            )
        return await self.build(target, self._clock.now())

    async def _routed(self, repos: Repos, chat: ChatRef) -> Destination | None:
        """D-60: ``/daily @channel``: a routed channel (or a main one) by its reference."""
        for target in [
            *await active_destinations(repos, self._cfg),
            *await routed_destinations(repos, self._cfg),
        ]:
            channel = target.channel
            if (chat.chat_id is not None and channel.chat_id == chat.chat_id) or (
                chat.username is not None
                and (channel.username or "").lower() == chat.username.lower()
            ):
                return target
        return None

    async def send_now(self, language: str | None, chat: ChatRef | None = None) -> str:
        """``/daily [lang | @channel] send``: today's brief now (the same key: still once a
        day)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            target = (
                await self._routed(repos, chat)
                if chat is not None
                else await destination_for(repos, self._cfg, language)
            )
            if target is None:
                return "no_route" if chat is not None else "no_destination"
            if await repos.settings.get(PAUSED_KEY, False):
                return "paused"
            day, _ = self._due(target, now)
            existing = await repos.published.get(brief_key(target.channel.chat_id, day))
            if existing is not None and existing.status in (
                SendStatus.SENT.value,
                SendStatus.UNCERTAIN.value,
            ):
                return "already"
        return await self._send(target, now)

    # ---------------------------------------------------------------- building
    async def build(self, target: Destination, now: datetime) -> Brief:
        cfg = self._cfg.pipeline.daily
        pack = self._cfg.languages.pack(target.language)
        chat_id = target.channel.chat_id
        day = now.astimezone(ZoneInfo(pack.timezone)).date()
        icons = status_icons(self._cfg)
        async with self._db.tx() as repos:
            last = await repos.reports.last_brief(chat_id)
            start = now - timedelta(hours=cfg.window_hours)
            after_last = last is not None and last >= start
            if last is not None and after_last:
                start = last  # what the last brief listed is not listed again
            sent = await repos.reports.sent_items(chat_id, start, now, after_start=after_last)
            # D-60: the copies this channel shows (a routed channel, or a main one that also
            # takes copies) are its news too
            copies = await repos.copies.sent_to(
                target.channel.id, start, now, after_start=after_last
            )
            posts: dict[uuid.UUID, TelegramPost] = {}
            articles: dict[uuid.UUID, Article] = {}
            for entry in sent:
                if entry.post_id is not None:
                    post = await repos.posts.get(entry.post_id)
                    if post is not None:
                        posts[post.id] = post
                elif entry.article_id is not None:
                    article = await repos.articles.get(entry.article_id)
                    if article is not None:
                        articles[article.id] = article
            posts.update(
                await repos.feed.posts(
                    [
                        c.telegram_post_id
                        for c in copies
                        if c.telegram_post_id is not None and c.telegram_post_id not in posts
                    ]
                )
            )
            articles.update(
                await repos.feed.articles(
                    [
                        c.article_id
                        for c in copies
                        if c.article_id is not None and c.article_id not in articles
                    ]
                )
            )
            event_of = await repos.reports.event_of_items(list(posts), list(articles))
            events = await repos.reports.events(list(event_of.values()))
            sources = {c.chat_id: c for c in await repos.channels.sources()}
        lines: list[BriefLine] = []
        listed: set[uuid.UUID] = set()
        for entry in sent:
            item: TelegramPost | Article | None = None
            if entry.post_id is not None:
                item = posts.get(entry.post_id)
            elif entry.article_id is not None:
                item = articles.get(entry.article_id)
            if item is None or item.withdrawn_at is not None:
                continue
            if isinstance(item, TelegramPost):
                headline = post_headline(item, cfg.headline_chars)
                channel = sources.get(item.chat_id)
                username = item.chat_username or (channel.username if channel else None)
                source = f"@{username}" if username else (channel.title if channel else "") or "-"
            else:
                headline = first_line(article_parts(item, pack)[0], cfg.headline_chars)
                source = article_site(item)
            if not headline:
                continue  # a post with media only: nothing to list
            event = events.get(event_of.get(item.id, -1))
            listed.add(item.id)
            lines.append(
                BriefLine(
                    headline=headline,
                    url=message_link(target.channel.username, chat_id, entry.message_id),
                    status=brief_status(item, event, pack, icons),
                    source=source,
                    importance=int(event.importance or 0) if event is not None else 0,
                    published_at=entry.published_at,
                    event_id=event.id if event is not None else None,
                )
            )
        for copy in copies:  # D-60
            copied: TelegramPost | Article | None = (
                posts.get(copy.telegram_post_id)
                if copy.telegram_post_id is not None
                else articles.get(copy.article_id)
                if copy.article_id is not None
                else None
            )
            if (
                copied is None
                or copied.withdrawn_at is not None
                or copied.id in listed
                or not copy.message_ids
                or copy.sent_at is None
            ):
                continue
            headline = copy_headline(copy, copied, pack, cfg.headline_chars)
            if not headline:
                continue
            listed.add(copied.id)
            event = events.get(event_of.get(copied.id, -1))
            lines.append(
                BriefLine(
                    headline=headline,
                    url=message_link(target.channel.username, chat_id, int(copy.message_ids[0])),
                    status=brief_status(copied, event, pack, icons),
                    source=item_source(copied, sources),
                    importance=int(event.importance or 0) if event is not None else 0,
                    published_at=copy.sent_at,
                    event_id=event.id if event is not None else None,
                )
            )
        chosen = pick(lines, cfg.max_items)
        if len(chosen) < cfg.min_items:
            return Brief(target.language, chat_id, day.isoformat(), None, len(chosen))
        text = self._render(target, pack, day, chosen)
        while visible_len(text) > TEXT_LIMIT and len(chosen) > cfg.min_items:
            chosen = chosen[:-1]  # the least important goes first
            text = self._render(target, pack, day, chosen)
        if visible_len(text) > TEXT_LIMIT:
            return Brief(target.language, chat_id, day.isoformat(), None, len(chosen))
        return Brief(target.language, chat_id, day.isoformat(), text, len(chosen))

    def _render(
        self, target: Destination, pack: LanguagePack, day: date, chosen: list[BriefLine]
    ) -> str:
        return self._renderer.daily(
            title=pack.daily_title,
            date=date_text(day, pack),
            lines=[
                DailyLine(
                    n=number(i, pack),
                    headline=line.headline,
                    url=line.url,
                    status=line.status,
                    source=line.source,
                )
                for i, line in enumerate(chosen, 1)
            ],
            cta_text=target.settings.cta_text,
            destination_username=target.channel.username,
            language=target.language,
        )

    # ---------------------------------------------------------------- sending
    async def _send(self, target: Destination, now: datetime) -> str:
        brief = await self.build(target, now)
        chat_id = target.channel.chat_id
        if brief.text is None:
            await self._done(chat_id, brief.day, "daily_skipped", items=brief.items)
            return f"skipped:{brief.items}"
        op = SendOp(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": brief.text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
            "text",
            "text",
            brief.text,
        )
        try:
            result = await self._publisher.send_op(
                brief_key(chat_id, brief.day),
                op,
                None,
                SendKind.DAILY,
                chat_id,
                None,
                None,
                {"daily": brief.day, "items": brief.items, "language": brief.language},
            )
        except Deferred:
            return "busy"  # a 429 or a claim held elsewhere: the next tick tries again
        await self._done(
            chat_id,
            brief.day,
            "daily_sent" if result.status == "sent" else f"daily_{result.status}",
            items=brief.items,
            error=result.error,
        )
        return result.status

    async def _done(self, chat_id: int, day: str, event: str, **context: Any) -> None:
        async with self._db.tx() as repos:
            done = dict(await repos.settings.get(DAILY_DONE_KEY, {}) or {})
            done[str(chat_id)] = day
            await repos.settings.set(DAILY_DONE_KEY, done, self._clock.now())
            await repos.logs.add(
                event,
                self._clock.now(),
                level="info" if event in ("daily_sent", "daily_skipped") else "warning",
                chat_id=chat_id,
                day=day,
                **context,
            )
