"""Parsing a channel post (spec §10 unit tests): text, entities, every media kind, albums,
protected content, unsupported and service messages."""

from __future__ import annotations

from typing import Any

import pytest

from tests.fakes import Updates
from wanger_rapnews.core.telegram_types import Message
from wanger_rapnews.ingestion.albums import album_caption, album_item, merge_item
from wanger_rapnews.ingestion.extract import extract

CHANNEL = {"id": -1001111111111, "type": "channel", "title": "Rap Source", "username": "rap_source"}


def _message(update: dict[str, Any]) -> Message:
    body = update.get("channel_post") or update["edited_channel_post"]
    return Message.model_validate(body)


def test_a_text_post_with_entities() -> None:
    u = Updates()
    entities = [{"type": "bold", "offset": 0, "length": 5}]
    ext = extract(_message(u.post(CHANNEL, 7, text="آلبوم جدید", entities=entities)))
    assert (ext.chat_id, ext.chat_username, ext.message_id) == (CHANNEL["id"], "rap_source", 7)
    assert ext.body == "آلبوم جدید" and ext.entities == entities
    assert ext.media == [] and ext.unsupported is None and ext.service is None
    assert ext.media_group_id is None and ext.edit_date is None


@pytest.mark.parametrize("kind", ["photo", "video", "audio", "document", "animation", "voice"])
def test_every_media_kind_keeps_its_file_ids(kind: str) -> None:
    u = Updates()
    ext = extract(_message(u.post(CHANNEL, 8, caption="کاور", media=kind)))
    assert [m.type for m in ext.media] == [kind]
    item = ext.media[0]
    assert item.file_unique_id == f"U_{kind}_8" and item.file_id and item.has_caption
    if kind == "photo":
        assert item.file_id == "FILE_photo_8"  # the largest size, not the thumbnail


def test_an_edit_and_protected_content_are_seen() -> None:
    u = Updates()
    ext = extract(
        _message(u.post(CHANNEL, 9, text="ویرایش", edit=True, has_protected_content=True))
    )
    assert ext.edit_date is not None and ext.has_protected_content


def test_unsupported_service_and_unknown_content() -> None:
    u = Updates()
    poll = extract(_message(u.post(CHANNEL, 10, poll={"id": "1", "question": "?"})))
    assert poll.unsupported == "poll"
    pinned = extract(_message(u.post(CHANNEL, 11, pinned_message={"message_id": 3})))
    assert pinned.service == "pinned_message"
    newer = extract(
        _message(u.post(CHANNEL, 12, hologram={"file_id": "H", "file_unique_id": "UH"}))
    )
    assert [(m.type, m.known) for m in newer.media] == [("hologram", False)]  # → copyMessage


def test_album_items_become_one_ordered_album() -> None:
    u = Updates()

    def item(mid: int, caption: str | None = None) -> dict[str, Any]:
        update = u.post(CHANNEL, mid, media="photo", media_group_id="g1", caption=caption)
        return album_item(extract(_message(update)))

    media: list[dict[str, Any]] = []
    for each in (item(22), item(21, "آلبوم"), item(23)):  # items may arrive in any order
        media = merge_item(media, each)
    media = merge_item(media, item(22))  # the same update delivered again changes nothing
    assert [m["message_id"] for m in media] == [21, 22, 23]
    assert album_caption(media) == ("آلبوم", [])
