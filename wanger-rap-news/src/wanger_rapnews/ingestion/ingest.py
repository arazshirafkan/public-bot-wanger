"""Source-channel posts and edits (spec §5): guard → idempotency → album buffer → a stored
Event + a processing job. Runs inside the caller's transaction (the update is marked processed
in the same one, so a crash never half-handles an update).

Loop prevention, in order: an update from a destination (current or former) is dropped before
anything else; a message the bot sent itself (``bot_messages``) is dropped; a forward of a
destination post or of a bot message is stored as ``ignored_loop``; only ACTIVE SOURCE channels
are processed at all.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from wanger_rapnews.channel_settings import SourceSettings
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.telegram_types import Message
from wanger_rapnews.enums import ChannelRole, EditBehavior, JobKind, PostStatus
from wanger_rapnews.ingestion.albums import album_item, apply_media, enqueue_process, merge_item
from wanger_rapnews.ingestion.extract import Extracted, extract
from wanger_rapnews.ingestion.links import post_link
from wanger_rapnews.intelligence.edited import read_facts_again
from wanger_rapnews.ports import Clock
from wanger_rapnews.storage.models import Channel
from wanger_rapnews.storage.repositories import Repos

log = logging.getLogger("wanger_rapnews.ingest")

#: before publishing, an edit sends the post back through the pipeline
_NOT_YET_PUBLISHED = {
    PostStatus.RECEIVED.value,
    PostStatus.PROCESSING.value,
    PostStatus.PENDING_REVIEW.value,
    PostStatus.APPROVED.value,
}


@dataclass(slots=True)
class IngestResult:
    outcome: str
    post_id: uuid.UUID | None = None
    #: HTML notices for the admins, sent after the transaction commits
    notices: list[str] = field(default_factory=list)


class IngestService:
    def __init__(self, cfg: AppConfig, clock: Clock) -> None:
        self._cfg = cfg
        self._clock = clock

    @property
    def _attempts(self) -> int:
        return self._cfg.pipeline.publish.max_attempts

    # ---------------------------------------------------------------- guard
    async def _source(
        self, repos: Repos, ext: Extracted, *, edit: bool
    ) -> tuple[Channel | None, IngestResult | None]:
        now = self._clock.now()
        suffix = "_edit" if edit else ""
        if ext.chat_id in await repos.channels.destination_chat_ids():
            await repos.logs.add(
                f"ignored_destination{suffix}", now, chat_id=ext.chat_id, message_id=ext.message_id
            )
            return None, IngestResult(f"ignored_destination{suffix}")
        if await repos.bot_messages.exists(ext.chat_id, ext.message_id):
            return None, IngestResult(f"ignored_own{suffix}")
        channel = await repos.channels.by_chat_id(ext.chat_id)
        if channel is None or channel.role != ChannelRole.SOURCE.value:
            await repos.logs.add(
                f"ignored_unregistered{suffix}",
                now,
                level="warning",
                chat_id=ext.chat_id,
                title=ext.chat_title,
                username=ext.chat_username,
            )
            notices = []
            key = f"notice.unregistered.{ext.chat_id}"
            if not edit and not await repos.settings.get(key):
                await repos.settings.set(key, now.isoformat(), now)
                name = f"@{ext.chat_username}" if ext.chat_username else (ext.chat_title or "")
                notices.append(
                    f"📣 پستی از کانال ثبت‌نشدهٔ {esc(name)} (<code>{ext.chat_id}</code>) رسید و "
                    "نادیده گرفته شد. اگر منبع است: "
                    f"<code>/addsourcechannel {ext.chat_id}</code>"
                )
            return None, IngestResult(f"ignored_unregistered{suffix}", notices=notices)
        if not channel.active:
            return None, IngestResult(f"ignored_inactive{suffix}")
        if ext.service:
            await repos.logs.add("service_message", now, chat_id=ext.chat_id, kind=ext.service)
            if ext.service == "new_chat_title" or channel.title != ext.chat_title:
                channel.title = ext.chat_title
                channel.updated_at = now
            return None, IngestResult("ignored_service")
        username = ext.chat_username.lower() if ext.chat_username else None
        if channel.username != username or (ext.chat_title and channel.title != ext.chat_title):
            channel.username = username
            channel.title = ext.chat_title or channel.title
            channel.updated_at = now
        return channel, None

    async def _loop_reason(self, repos: Repos, ext: Extracted) -> str | None:
        origin = ext.forward_origin or {}
        if origin.get("type") != "channel":
            return None
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return None
        if chat_id in await repos.channels.destination_chat_ids():
            return "forward of a destination post"
        message_id = origin.get("message_id")
        if isinstance(message_id, int) and await repos.bot_messages.exists(chat_id, message_id):
            return "forward of a message this bot sent"
        return None

    # ---------------------------------------------------------------- posts
    def _values(self, channel: Channel, ext: Extracted, status: PostStatus) -> dict[str, Any]:
        now = self._clock.now()
        meta = {
            "link_preview_url": ext.link_preview_url,
            "show_caption_above_media": ext.show_caption_above_media or None,
            "protected_content": ext.has_protected_content or None,
        }
        return {
            "id": uuid.uuid4(),
            "chat_id": ext.chat_id,
            "chat_username": ext.chat_username,
            "source_channel_id": channel.id,
            "source_message_id": ext.message_id,
            "media_group_id": ext.media_group_id,
            "source_message_url": post_link(ext.chat_id, ext.chat_username, ext.message_id),
            "text": ext.text,
            "caption": ext.caption,
            "entities": ext.entities,
            "media": [m.as_dict() for m in ext.media],
            "date": ext.date,
            "edit_date": ext.edit_date,
            "reply_to": ext.reply_to,
            "forward_origin": ext.forward_origin,
            "author_signature": ext.author_signature,
            "processing_status": status.value,
            "content_version": 1,
            "token_count": 0,
            "normalized_text": "",
            "meta": {k: v for k, v in meta.items() if v is not None},
            "created_at": now,
            "updated_at": now,
        }

    async def on_post(self, repos: Repos, msg: Message) -> IngestResult:
        now = self._clock.now()
        ext = extract(msg)
        channel, stop = await self._source(repos, ext, edit=False)
        if stop is not None or channel is None:
            return stop or IngestResult("ignored")
        loop = await self._loop_reason(repos, ext)
        if ext.media_group_id and not ext.unsupported:
            return await self._album_part(repos, channel, ext, loop)
        status = PostStatus.RECEIVED
        reason = None
        if loop:
            status, reason = PostStatus.IGNORED_LOOP, loop
        elif ext.unsupported:
            status, reason = (
                PostStatus.IGNORED_UNSUPPORTED,
                f"unsupported content: {ext.unsupported}",
            )
        values = self._values(channel, ext, status)
        values["status_reason"] = reason
        post = await repos.posts.insert(values)
        if post is None:  # Telegram delivered this update again: never a second post
            existing = await repos.posts.by_message(ext.chat_id, ext.message_id)
            await repos.logs.add(
                "redelivered", now, post_id=existing.id if existing else None,
                message_id=ext.message_id,
            )  # fmt: skip
            return IngestResult("duplicate_update", existing.id if existing else None)
        await repos.logs.add(
            "received",
            now,
            post_id=post.id,
            chat_id=ext.chat_id,
            message_id=ext.message_id,
            media=[m.type for m in ext.media],
            status=status.value,
            reason=reason,
        )
        if status is PostStatus.RECEIVED:
            await enqueue_process(repos, post, now, self._attempts)
        return IngestResult(status.value, post.id)

    async def _album_part(
        self, repos: Repos, channel: Channel, ext: Extracted, loop: str | None
    ) -> IngestResult:
        now = self._clock.now()
        cfg = self._cfg.pipeline.albums
        assert ext.media_group_id is not None
        item = album_item(ext)
        post = await repos.posts.by_album(ext.chat_id, ext.media_group_id)
        if post is None:
            values = self._values(
                channel, ext, PostStatus.IGNORED_LOOP if loop else PostStatus.BUFFERED
            )
            values["media"] = [item]
            values["caption"] = ext.caption
            values["entities"] = ext.entities if ext.caption else []
            values["status_reason"] = loop
            values["buffer_until"] = now + timedelta(seconds=cfg.window_seconds)
            post = await repos.posts.insert(values)
            if post is not None:
                await repos.logs.add(
                    "album_started", now, post_id=post.id, message_id=ext.message_id,
                    media_group_id=ext.media_group_id,
                )  # fmt: skip
                return IngestResult("album_buffered", post.id)
            post = await repos.posts.by_album(ext.chat_id, ext.media_group_id)
            if post is None:  # the same message stored as a single post (impossible) — be safe
                return IngestResult("duplicate_update")
        media = list(post.media or [])
        if any(int(m["message_id"]) == ext.message_id for m in media):
            await repos.logs.add("redelivered", now, post_id=post.id, message_id=ext.message_id)
            return IngestResult("duplicate_update", post.id)
        if len(media) >= cfg.max_items:
            await repos.logs.add(
                "album_too_many_items", now, level="warning", post_id=post.id,
                message_id=ext.message_id,
            )  # fmt: skip
            return IngestResult("album_overflow", post.id)
        status = post.processing_status
        if status in (PostStatus.BUFFERED.value, PostStatus.IGNORED_LOOP.value):
            apply_media(post, merge_item(media, item))
            post.source_message_url = post_link(
                post.chat_id, post.chat_username, post.source_message_id
            )
            if status == PostStatus.BUFFERED.value:
                post.buffer_until = now + timedelta(seconds=cfg.window_seconds)
            post.updated_at = now
            await repos.logs.add(
                "album_part", now, post_id=post.id, message_id=ext.message_id,
                items=len(post.media or []),
            )  # fmt: skip
            return IngestResult("album_part", post.id)
        sent = await repos.published.for_post(post.id)
        if status in _NOT_YET_PUBLISHED and not sent:
            apply_media(post, merge_item(media, item))
            post.source_message_url = post_link(
                post.chat_id, post.chat_username, post.source_message_id
            )
            post.content_version += 1
            post.processing_status = PostStatus.RECEIVED.value
            post.review = None
            post.updated_at = now
            await repos.jobs.cancel_for_post(post.id, JobKind.PUBLISH.value, now)
            await enqueue_process(repos, post, now, self._attempts)
            await repos.logs.add(
                "album_late_part_merged", now, post_id=post.id, message_id=ext.message_id
            )
            return IngestResult("album_late_merged", post.id)
        meta = dict(post.meta or {})
        late = list(meta.get("late_parts") or [])
        late.append(ext.message_id)
        meta["late_parts"] = late
        post.meta = meta
        post.updated_at = now
        await repos.logs.add(
            "album_late_part", now, level="warning", post_id=post.id, message_id=ext.message_id
        )
        notices = []
        if cfg.notify_late_part and len(late) == 1:
            notices.append(
                f"🧩 یک عکس/ویدیوی آلبوم <code>{post.id.hex[:8]}</code> بعد از انتشار رسید؛ "
                "آلبوم جدا منتشر نمی‌شود. اگر لازم است، آن را دستی در کانال مقصد اضافه کنید."
            )
        return IngestResult("album_late_part", post.id, notices)

    # ---------------------------------------------------------------- edits
    async def on_edit(self, repos: Repos, msg: Message) -> IngestResult:
        now = self._clock.now()
        ext = extract(msg)
        channel, stop = await self._source(repos, ext, edit=True)
        if stop is not None or channel is None:
            return stop or IngestResult("ignored")
        post = await repos.posts.by_message(ext.chat_id, ext.message_id)
        if post is None and ext.media_group_id:
            post = await repos.posts.by_album(ext.chat_id, ext.media_group_id)
        if post is None:
            await repos.logs.add(
                "edit_unknown_post", now, chat_id=ext.chat_id, message_id=ext.message_id
            )
            return IngestResult("edit_unknown")
        settings = SourceSettings.of(
            await repos.channels.source_settings(channel.id), self._cfg.pipeline.defaults.source
        )
        before = (post.text, post.caption, post.entities, post.media)
        if post.media_group_id:
            apply_media(post, merge_item(list(post.media or []), album_item(ext)))
        else:
            post.text = ext.text
            post.caption = ext.caption
            post.entities = ext.entities
            post.media = [m.as_dict() for m in ext.media]
        if (post.text, post.caption, post.entities, post.media) == before:
            return IngestResult("edit_no_change", post.id)
        if settings.edit_behavior is EditBehavior.IGNORE:
            post.text, post.caption, post.entities, post.media = before
            await repos.logs.add("edit_ignored", now, post_id=post.id)
            return IngestResult("edit_ignored", post.id)
        post.edit_date = ext.edit_date
        post.updated_at = now
        status = post.processing_status
        if status == PostStatus.BUFFERED.value:
            await repos.logs.add("edit_while_buffered", now, post_id=post.id)
            return IngestResult("edit_buffered", post.id)
        # D-56: whatever its status, an event member's facts read the edited text again
        await read_facts_again(repos, self._cfg, post, now)
        sent = await repos.published.for_post(post.id)
        if status in _NOT_YET_PUBLISHED and not sent:
            post.content_version += 1
            post.processing_status = PostStatus.RECEIVED.value
            post.review = None
            await repos.jobs.cancel_for_post(post.id, JobKind.PUBLISH.value, now)
            await enqueue_process(repos, post, now, self._attempts)
            await repos.logs.add(
                "edit_before_publish", now, post_id=post.id, version=post.content_version
            )
            return IngestResult("edit_reprocess", post.id)
        if status == PostStatus.PUBLISHED.value or (status in _NOT_YET_PUBLISHED and sent):
            post.content_version += 1
            post.pending_edit = None
            await repos.jobs.enqueue(
                key=f"edit:{post.id}:v{post.content_version}",
                kind=JobKind.EDIT.value,
                post_id=post.id,
                now=now,
                max_attempts=self._attempts,
                details={"version": post.content_version},
            )
            await repos.logs.add(
                "edit_queued",
                now,
                post_id=post.id,
                version=post.content_version,
                behavior=settings.edit_behavior.value,
            )
            return IngestResult("edit_queued", post.id)
        await repos.logs.add("edit_after_final", now, post_id=post.id, status=status)
        return IngestResult("edit_stored", post.id)
