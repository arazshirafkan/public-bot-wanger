"""A channel post (Bot API ``Message``) → the values stored in ``telegram_posts``. Pure.

Media is kept as ``file_id`` / ``file_unique_id`` (spec §4): the bot re-sends files by
``file_id``, which stays valid even when the source deletes its post.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from wanger_rapnews.core.telegram_types import Message

#: media this bot re-sends itself (sendPhoto …, sendMediaGroup)
KNOWN_MEDIA = ("photo", "video", "animation", "document", "audio", "voice", "video_note", "sticker")
#: content the bot does not publish (logged as ``ignored_unsupported``)
UNSUPPORTED = (
    "poll",
    "location",
    "venue",
    "contact",
    "dice",
    "game",
    "invoice",
    "paid_media",
    "giveaway",
    "giveaway_winners",
    "story",
    "checklist",
    "successful_payment",
)
#: service messages (title changed, pinned …): logged only, never a post
SERVICE = (
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "pinned_message",
    "message_auto_delete_timer_changed",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "channel_chat_created",
    "group_chat_created",
    "supergroup_chat_created",
    "new_chat_members",
    "left_chat_member",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "boost_added",
    "chat_background_set",
    "giveaway_created",
    "giveaway_completed",
    "gift",
    "unique_gift",
    "paid_message_price_changed",
    "direct_message_price_changed",
    "checklist_tasks_done",
    "checklist_tasks_added",
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "write_access_allowed",
    "proximity_alert_triggered",
)


@dataclass(frozen=True, slots=True)
class MediaItem:
    message_id: int
    type: str
    file_id: str | None
    file_unique_id: str | None
    #: False: a kind this bot does not know (a newer Bot API type) — copied with copyMessage
    known: bool = True
    has_spoiler: bool = False
    #: the item that carried the album's caption
    has_caption: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "type": self.type,
            "file_id": self.file_id,
            "file_unique_id": self.file_unique_id,
            "known": self.known,
            "has_spoiler": self.has_spoiler,
            "has_caption": self.has_caption,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MediaItem:
        return cls(
            message_id=int(data["message_id"]),
            type=str(data["type"]),
            file_id=data.get("file_id"),
            file_unique_id=data.get("file_unique_id"),
            known=bool(data.get("known", True)),
            has_spoiler=bool(data.get("has_spoiler", False)),
            has_caption=bool(data.get("has_caption", False)),
        )


@dataclass(frozen=True, slots=True)
class Extracted:
    chat_id: int
    chat_username: str | None
    chat_title: str | None
    message_id: int
    media_group_id: str | None
    date: datetime
    edit_date: datetime | None
    text: str | None
    caption: str | None
    entities: list[dict[str, Any]]
    media: list[MediaItem]
    forward_origin: dict[str, Any] | None
    author_signature: str | None
    reply_to: int | None
    has_protected_content: bool
    show_caption_above_media: bool
    link_preview_url: str | None
    #: why the post cannot be published (None = it can)
    unsupported: str | None = None
    #: a service message (None = a real post)
    service: str | None = None
    extra_kinds: list[str] = field(default_factory=list)

    @property
    def body(self) -> str:
        return self.text or self.caption or ""


def _ts(value: int | None) -> datetime | None:
    return None if value is None else datetime.fromtimestamp(value, UTC)


def _unknown_media(extra: dict[str, Any], message_id: int) -> list[MediaItem]:
    """A field shaped like a file (``file_unique_id``) that this Bot API model does not know."""
    out = []
    for key, value in extra.items():
        candidate = value[-1] if isinstance(value, list) and value else value
        if isinstance(candidate, dict) and candidate.get("file_unique_id"):
            out.append(
                MediaItem(
                    message_id=message_id,
                    type=key,
                    file_id=candidate.get("file_id"),
                    file_unique_id=str(candidate["file_unique_id"]),
                    known=False,
                )
            )
    return out


def extract(msg: Message) -> Extracted:
    extra = dict(msg.model_extra or {})
    service = next((key for key in SERVICE if key in extra), None)
    unsupported = next((key for key in UNSUPPORTED if key in extra), None)
    caption = msg.caption
    media = [
        MediaItem(
            message_id=msg.message_id,
            type=kind,
            file_id=ref.file_id,
            file_unique_id=ref.file_unique_id,
            has_spoiler=msg.has_media_spoiler,
            has_caption=bool(caption),
        )
        for kind, ref in msg.media()
    ]
    if not media and unsupported is None:
        media = _unknown_media(extra, msg.message_id)
    entities = [e.model_dump(exclude_none=True) for e in msg.body_entities]
    if not (msg.text or caption or media) and service is None and unsupported is None:
        unsupported = "empty"
    preview = msg.link_preview_options or {}
    return Extracted(
        chat_id=msg.chat.id,
        chat_username=msg.chat.username,
        chat_title=msg.chat.title,
        message_id=msg.message_id,
        media_group_id=msg.media_group_id,
        date=_ts(msg.date) or datetime.now(UTC),
        edit_date=_ts(msg.edit_date),
        text=msg.text,
        caption=caption,
        entities=entities,
        media=media,
        forward_origin=(
            msg.forward_origin.model_dump(exclude_none=True) if msg.forward_origin else None
        ),
        author_signature=msg.author_signature,
        reply_to=msg.reply_to_message.message_id if msg.reply_to_message else None,
        has_protected_content=msg.has_protected_content,
        show_caption_above_media=msg.show_caption_above_media,
        link_preview_url=str(preview["url"]) if isinstance(preview.get("url"), str) else None,
        unsupported=unsupported,
        service=service,
        extra_kinds=sorted(extra),
    )
