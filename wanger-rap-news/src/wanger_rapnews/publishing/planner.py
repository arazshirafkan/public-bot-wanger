"""Which Bot API calls publish a post (spec §4). Pure: the publisher executes the plan.

- text only → ``sendMessage`` (split at 4096, attribution whole in the last message)
- one photo / video / animation / document / audio / voice → ``send<Kind>`` by ``file_id``
  with the attributed caption (the file id stays valid even if the source deletes its post)
- video note / sticker (no caption) → the media, then the text as a reply
- album → ONE ``sendMediaGroup`` (the caption on the item that had it) — never split
- a media kind this bot does not know → ``copyMessage`` / ``copyMessages`` (album grouping kept)
- caption too long → ``fit_caption`` (``separate_text`` or ``truncate``)
- ``fallback``: text-only messages, used when the media cannot be sent, so the text is never lost
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_rapnews.config.models import PublishConfig
from wanger_rapnews.enums import CaptionOverflow
from wanger_rapnews.ingestion.extract import MediaItem
from wanger_rapnews.publishing.fit import fit_caption, fit_text

SEND_METHOD = {
    "photo": "sendPhoto",
    "video": "sendVideo",
    "animation": "sendAnimation",
    "document": "sendDocument",
    "audio": "sendAudio",
    "voice": "sendVoice",
    "video_note": "sendVideoNote",
    "sticker": "sendSticker",
}
NO_CAPTION = {"video_note", "sticker"}
SPOILER = {"photo", "video", "animation"}
ABOVE_MEDIA = {"photo", "video", "animation"}
GROUPABLE = {"photo", "video", "document", "audio"}


@dataclass(frozen=True, slots=True)
class SendOp:
    method: str
    payload: dict[str, Any]
    part: str  # main | text | fallback
    #: what an edit of this message changes: caption | text | None
    text_kind: str | None = None
    #: the text / caption this op shows (for the record and for edits)
    shown: str | None = None
    #: reply to the first message of the plan
    reply_to_first: bool = False
    #: sendMediaGroup: the index of the item that carries the caption
    caption_index: int | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    layout: str  # text | media | album | copy | copy_album
    ops: list[SendOp]
    fallback: list[SendOp] = field(default_factory=list)
    caption_layout: str | None = None


@dataclass(frozen=True, slots=True)
class PlanInput:
    chat_id: int
    source_chat_id: int
    media: Sequence[MediaItem]
    body: str  # HTML of the news part (may be empty)
    footer: str  # HTML of the attribution + CTA
    head: str | None  # the headline line (AI modes) for a short caption
    preserve_media: bool
    overflow: CaptionOverflow
    can_truncate: bool  # truncate needs the link to the original post
    show_caption_above_media: bool
    link_preview: dict[str, Any]
    #: album items' own captions (HTML) by message id, kept on their item
    item_captions: dict[int, str] = field(default_factory=dict)


def _text_ops(inp: PlanInput, cfg: PublishConfig, part: str, *, reply: bool) -> list[SendOp]:
    if not inp.body.strip() and part == "fallback":
        return []
    chunks = fit_text(inp.body, inp.footer, limit=cfg.text_limit)
    return [
        SendOp(
            method="sendMessage",
            payload={
                "chat_id": inp.chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "link_preview_options": inp.link_preview,
            },
            part=part,
            text_kind="text",
            shown=chunk,
            reply_to_first=reply and i == 0,
        )
        for i, chunk in enumerate(chunks)
    ]


def _caption_fields(item: MediaItem, caption: str, inp: PlanInput) -> dict[str, Any]:
    fields: dict[str, Any] = {"caption": caption, "parse_mode": "HTML"}
    if inp.show_caption_above_media and item.type in ABOVE_MEDIA:
        fields["show_caption_above_media"] = True
    return fields


def build_plan(inp: PlanInput, cfg: PublishConfig) -> Plan:
    media = sorted(inp.media, key=lambda m: m.message_id)
    if not inp.preserve_media or not media:
        return Plan(layout="text", ops=_text_ops(inp, cfg, "text", reply=False))
    fallback = _text_ops(inp, cfg, "fallback", reply=False)
    fit = fit_caption(
        inp.body,
        inp.footer,
        caption_limit=cfg.caption_limit,
        text_limit=cfg.text_limit,
        overflow=inp.overflow,
        can_truncate=inp.can_truncate,
        head=inp.head,
    )
    follow = [
        SendOp(
            method="sendMessage",
            payload={
                "chat_id": inp.chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "link_preview_options": inp.link_preview,
            },
            part="text",
            text_kind="text",
            shown=chunk,
            reply_to_first=i == 0,
        )
        for i, chunk in enumerate(fit.follow_up)
    ]
    if len(media) == 1:
        item = media[0]
        if not item.known or not item.file_id:
            op = SendOp(
                method="copyMessage",
                payload={
                    "chat_id": inp.chat_id,
                    "from_chat_id": inp.source_chat_id,
                    "message_id": item.message_id,
                    **_caption_fields(item, fit.caption, inp),
                },
                part="main",
                text_kind="caption",
                shown=fit.caption,
            )
            return Plan("copy", [op, *follow], fallback, fit.layout)
        if item.type in NO_CAPTION:
            op = SendOp(
                method=SEND_METHOD[item.type],
                payload={"chat_id": inp.chat_id, item.type: item.file_id},
                part="main",
            )
            texts = _text_ops(inp, cfg, "text", reply=True)
            return Plan("media", [op, *texts], fallback, "separate_text")
        payload: dict[str, Any] = {
            "chat_id": inp.chat_id,
            item.type: item.file_id,
            **_caption_fields(item, fit.caption, inp),
        }
        if item.has_spoiler and item.type in SPOILER:
            payload["has_spoiler"] = True
        op = SendOp(
            method=SEND_METHOD[item.type],
            payload=payload,
            part="main",
            text_kind="caption",
            shown=fit.caption,
        )
        return Plan("media", [op, *follow], fallback, fit.layout)
    # an album: one call, never split
    groupable = all(m.known and m.file_id and m.type in GROUPABLE for m in media)
    if not groupable:
        op = SendOp(
            method="copyMessages",
            payload={
                "chat_id": inp.chat_id,
                "from_chat_id": inp.source_chat_id,
                "message_ids": [m.message_id for m in media],
                "remove_caption": True,
            },
            part="main",
        )
        texts = _text_ops(inp, cfg, "text", reply=True)
        return Plan("copy_album", [op, *texts], fallback, "separate_text")
    caption_index = next((i for i, m in enumerate(media) if m.has_caption), 0)
    items: list[dict[str, Any]] = []
    for i, item in enumerate(media):
        entry: dict[str, Any] = {"type": item.type, "media": item.file_id}
        if item.has_spoiler and item.type in SPOILER:
            entry["has_spoiler"] = True
        if i == caption_index:
            entry.update(_caption_fields(item, fit.caption, inp))
        elif item.message_id in inp.item_captions:
            entry.update(_caption_fields(item, inp.item_captions[item.message_id], inp))
        items.append(entry)
    op = SendOp(
        method="sendMediaGroup",
        payload={"chat_id": inp.chat_id, "media": items},
        part="main",
        text_kind="caption",
        shown=fit.caption,
        caption_index=caption_index,
    )
    return Plan("album", [op, *follow], fallback, fit.layout)
