"""Media groups (spec §4): Telegram sends every album item as its own update. Items are merged
into ONE ``telegram_posts`` row (UNIQUE chat_id + media_group_id) while it is ``buffered``; when
no new item arrived for ``albums.window_seconds`` the album is complete and processed once.
An item arriving later is merged if the post is not published yet; after publishing it is only
logged (and the admins told once) — an album is never split into separate news."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from wanger_rapnews.enums import JobKind, PostStatus
from wanger_rapnews.ingestion.extract import Extracted
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import TelegramPost
from wanger_rapnews.storage.repositories import Repos


def album_item(ext: Extracted) -> dict[str, Any]:
    """One album item; its own caption is kept on it."""
    item: dict[str, Any] = ext.media[0].as_dict() if ext.media else {
        "message_id": ext.message_id, "type": "unknown", "file_id": None,
        "file_unique_id": None, "known": False, "has_spoiler": False, "has_caption": False,
    }  # fmt: skip
    if ext.caption:
        item["caption"] = ext.caption
        item["caption_entities"] = ext.entities
        item["has_caption"] = True
    return item


def merge_item(media: list[dict[str, Any]], item: dict[str, Any]) -> list[dict[str, Any]]:
    """Replace the item with the same message id (an edit) or add it; ordered by message id."""
    others = [m for m in media if int(m["message_id"]) != int(item["message_id"])]
    return sorted([*others, item], key=lambda m: int(m["message_id"]))


def album_caption(media: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
    """The album caption: the first item (by message id) that has one."""
    for item in sorted(media, key=lambda m: int(m["message_id"])):
        if item.get("caption"):
            return str(item["caption"]), list(item.get("caption_entities") or [])
    return None, []


def apply_media(post: TelegramPost, media: list[dict[str, Any]]) -> None:
    post.media = media
    post.caption, post.entities = album_caption(media)
    first = min(int(m["message_id"]) for m in media)
    post.source_message_id = min(post.source_message_id, first)


async def enqueue_process(repos: Repos, post: TelegramPost, now: datetime, attempts: int) -> None:
    await repos.jobs.enqueue(
        key=f"process:{post.id}:v{post.content_version}",
        kind=JobKind.PROCESS.value,
        post_id=post.id,
        now=now,
        max_attempts=attempts,
        details={"version": post.content_version},
    )


async def flush_due(db: Database, now: datetime, *, limit: int, attempts: int) -> int:
    """Albums whose window passed → ``received`` + a processing job."""
    async with db.tx() as repos:
        posts = await repos.posts.expired_buffers(now, limit)
        for post in posts:
            post.processing_status = PostStatus.RECEIVED.value
            post.updated_at = now
            await enqueue_process(repos, post, now, attempts)
            await repos.logs.add(
                "album_complete", now, post_id=post.id, items=len(post.media or [])
            )
        return len(posts)
