"""``/markdeleted <link>`` (spec §4–5): the Bot API never reports deletions, so an admin marks
them. The deletion is logged; a post not yet published is withdrawn; deleting the copy in the
destination happens only when the destination's ``mirror_deletes`` is on (off by default)."""

from __future__ import annotations

import sqlalchemy as sa

from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.destinations import destination_of_chat
from wanger_rapnews.enums import JobKind, PostStatus, SendStatus
from wanger_rapnews.ingestion.links import parse_post_link
from wanger_rapnews.ports import BotApi, Clock
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

_WITHDRAW = {
    PostStatus.BUFFERED.value,
    PostStatus.RECEIVED.value,
    PostStatus.PROCESSING.value,
    PostStatus.PENDING_REVIEW.value,
    PostStatus.APPROVED.value,
}


async def _find(repos: Repos, chat_id: int, message_id: int) -> TelegramPost | None:
    post = await repos.posts.by_message(chat_id, message_id)
    if post is not None:
        return post
    # an album item other than the first: look at the albums just before it
    stmt = (
        sa.select(TelegramPost)
        .where(
            TelegramPost.chat_id == chat_id,
            TelegramPost.media_group_id.is_not(None),
            TelegramPost.source_message_id <= message_id,
            TelegramPost.source_message_id > message_id - 10,
        )
        .order_by(TelegramPost.source_message_id.desc())
    )
    for album in (await repos.session.scalars(stmt)).all():
        if any(int(m["message_id"]) == message_id for m in album.media or []):
            return album
    return None


class DeletionService:
    def __init__(self, db: Database, api: BotApi | None, cfg: AppConfig, clock: Clock) -> None:
        self._db = db
        self._api = api
        self._cfg = cfg
        self._clock = clock

    async def mark_deleted(self, raw_link: str, admin_id: int) -> str:
        ref = parse_post_link(raw_link)
        if ref is None:
            return (
                "لینک معتبر نیست. نمونه: <code>https://t.me/channel/123</code> یا "
                "<code>https://t.me/c/1234567890/123</code>"
            )
        now = self._clock.now()
        async with self._db.tx() as repos:
            channel = (
                await repos.channels.by_username(ref.username)
                if ref.username
                else await repos.channels.by_chat_id(ref.chat_id or 0)
            )
            if channel is None:
                return "این کانال در ربات ثبت نشده است."
            post = await _find(repos, channel.chat_id, ref.message_id)
            if post is None:
                return "این پست در پایگاه داده نیست (شاید پیش از ثبت منبع منتشر شده)."
            sid = short_id(post.id)
            post.source_deleted_at = now
            post.updated_at = now
            await repos.logs.add(
                "source_deleted", now, post_id=post.id, by=admin_id, link=raw_link.strip()[:200]
            )
            if post.processing_status in _WITHDRAW and not await repos.published.for_post(post.id):
                post.processing_status = PostStatus.REJECTED.value
                post.status_reason = "deleted in the source channel"
                await repos.jobs.cancel_for_post(post.id, JobKind.PUBLISH.value, now)
                await repos.jobs.cancel_for_post(post.id, JobKind.PROCESS.value, now)
                return f"🗑 حذف ثبت شد و پست <code>{sid}</code> منتشر نخواهد شد."
            rows = [
                r
                for r in await repos.published.for_post(post.id)
                if r.status == SendStatus.SENT.value and r.kind in ("post", "correction")
            ]
            sent: dict[int, list[int]] = {}
            for row in rows:
                sent.setdefault(row.destination_chat_id, []).extend(
                    row.destination_message_ids or []
                )
            # D-26: each channel's own mirror_deletes — the post is in the channel of its
            # language, which need not be the channel that is active today
            targets: dict[int, list[int]] = {}
            for chat_id, message_ids in sent.items():
                target = await destination_of_chat(repos, self._cfg, chat_id)
                settings = (
                    target.settings
                    if target is not None
                    else DestinationConfig.of(None, self._cfg.pipeline.defaults.destination)
                )
                if settings.mirror_deletes:
                    targets[chat_id] = message_ids
        if not targets:
            return (
                f"🗑 حذف پست <code>{sid}</code> در منبع ثبت شد. "
                "(حذف از کانال مقصد خاموش است: mirror_deletes)"
            )
        if self._api is None:
            return f"🗑 حذف ثبت شد؛ توکن ربات تنظیم نیست، پس از مقصد حذف نشد (<code>{sid}</code>)."
        problems = []
        for chat_id, message_ids in targets.items():
            try:
                await self._api.call(
                    "deleteMessages", {"chat_id": chat_id, "message_ids": message_ids[:100]}
                )
            except TelegramError as exc:
                problems.append(exc.description)
        async with self._db.tx() as repos:
            await repos.logs.add(
                "destination_deleted" if not problems else "destination_delete_failed",
                self._clock.now(), post_id=post.id, errors=problems or None,
            )  # fmt: skip
        if problems:
            return (
                f"🗑 حذف ثبت شد، ولی پاک‌کردن از مقصد نشد ({esc(problems[0])}). "
                "تلگرام فقط پیام‌های کمتر از ۴۸ ساعت را پاک می‌کند."
            )
        return f"🗑 حذف ثبت شد و پست <code>{sid}</code> از کانال مقصد هم پاک شد."
