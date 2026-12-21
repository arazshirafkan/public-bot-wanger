"""Acceptance 4–9: every post type is stored and published, an album is one event and one
album post, links are right, COPY respects the 1024 caption limit, a re-delivered update makes
no duplicate, and the bot never loops."""

from __future__ import annotations

import pytest

from tests.conftest import DEST_ID, OWNER, PRIVATE_ID, SOURCE2_ID, SOURCE_ID, Harness
from tests.fakes import BOT_ID, parse_html, utf16_len
from wanger_rapnews.core.telegram_client import TelegramNotSent

# ------------------------------------------------------------------ 4. every type is stored


@pytest.mark.parametrize(
    ("media", "method"),
    [
        ("photo", "sendPhoto"),
        ("video", "sendVideo"),
        ("audio", "sendAudio"),
        ("document", "sendDocument"),
        ("animation", "sendAnimation"),
        ("voice", "sendVoice"),
    ],
)
async def test_each_media_type_is_stored_and_sent_by_file_id(
    ready: Harness, media: str, method: str
) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 20, caption="ترک جدید", media=media))
    await h.run()
    post = await h.post(SOURCE_ID, 20)
    assert post.processing_status == "published"
    assert [m["type"] for m in post.media] == [media]
    assert post.media[0]["file_id"] == f"FILE_{media}_20"
    calls = [(m, p) for m, p in h.tg.calls if p.get("chat_id") == DEST_ID and m.startswith("send")]
    assert [m for m, _ in calls] == [method]
    assert calls[0][1][media] == f"FILE_{media}_20"
    caption = h.destination()[0]["caption"]
    assert "ترک جدید" in caption and "📰 منبع: @rap_source" in caption


async def test_text_post_is_stored_with_its_entities(ready: Harness) -> None:
    h = ready
    entities = [{"type": "bold", "offset": 0, "length": 4},
                {"type": "text_link", "offset": 4, "length": 3, "url": "https://example.com/a?b=1&c=2"}]  # fmt: skip
    await h.deliver(h.u.post(h.source(), 21, text="خبر مهم <رپ>", entities=entities))
    await h.run()
    post = await h.post(SOURCE_ID, 21)
    assert post.text == "خبر مهم <رپ>" and post.entities
    html = h.destination()[0]["html"]
    assert "<b>خبر </b>" in html
    assert '<a href="https://example.com/a?b=1&amp;c=2">مهم</a>' in html
    assert "&lt;رپ&gt;" in html  # source text is escaped, never markup


async def test_video_note_and_sticker_get_the_text_as_a_reply(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 22, media="sticker"))
    await h.run()
    methods = h.tg.methods(DEST_ID)
    assert methods == ["sendSticker", "sendMessage"]
    reply = h.destination()[1]
    assert reply["reply_to"] == h.destination()[0]["message_id"]
    assert "📰 منبع: @rap_source" in reply["text"]


async def test_unknown_content_is_copied_and_unsupported_is_ignored(ready: Harness) -> None:
    h = ready
    # a file-like field this Bot API model does not know yet → copyMessage keeps it intact
    future = h.u.post(h.source(), 23, caption="نوع تازه",
                      hologram={"file_id": "HOLO", "file_unique_id": "UH"})  # fmt: skip
    poll = h.u.post(h.source(), 24, poll={"id": "1", "question": "?", "options": []})
    paid = h.u.post(h.source(), 25, caption="ویژه", paid_media={"star_count": 5, "paid_media": []})
    await h.deliver(future, poll, paid)
    await h.run()
    assert (await h.post(SOURCE_ID, 24)).processing_status == "ignored_unsupported"
    assert (await h.post(SOURCE_ID, 25)).processing_status == "ignored_unsupported"
    assert (await h.post(SOURCE_ID, 23)).processing_status == "published"
    copies = [p for m, p in h.tg.calls if m == "copyMessage"]
    assert len(copies) == 1 and copies[0]["message_id"] == 23
    assert "📰 منبع: @rap_source" in copies[0]["caption"]
    assert h.tg.methods(DEST_ID) == ["copyMessage"]


# ------------------------------------------------------------------ 5. albums


async def _album(h: Harness, chat: dict, ids: list[int], *, group: str = "A1",
                 kinds: list[str] | None = None, caption_on: int | None = None) -> None:  # fmt: skip
    kinds = kinds or ["photo"] * len(ids)
    for i, (mid, kind) in enumerate(zip(ids, kinds, strict=True)):
        caption = (
            "آلبوم تصاویر کنسرت" if i == (caption_on if caption_on is not None else 0) else None
        )
        await h.deliver(h.u.post(chat, mid, caption=caption, media=kind, media_group_id=group))


async def test_an_album_is_one_event_and_one_album_post(ready: Harness) -> None:
    h = ready
    await _album(h, h.source(), [30, 31, 32], kinds=["photo", "video", "photo"], caption_on=1)
    await h.run()
    posts = [p for p in await h.posts() if p.chat_id == SOURCE_ID]
    assert len(posts) == 1  # one Event
    post = posts[0]
    assert post.media_group_id == "A1"
    assert [m["message_id"] for m in post.media] == [30, 31, 32]
    groups = [p for m, p in h.tg.calls if m == "sendMediaGroup"]
    assert len(groups) == 1 and len(groups[0]["media"]) == 3  # one album post, never split
    assert h.tg.methods(DEST_ID) == ["sendMediaGroup"]
    sent = h.destination()
    assert len({m["media_group_id"] for m in sent}) == 1
    captioned = [m for m in sent if m.get("caption")]
    assert len(captioned) == 1 and captioned[0]["media"]["type"] == "video"  # its own item
    assert "📰 منبع: @rap_source" in captioned[0]["caption"]
    assert post.source_message_url == "https://t.me/rap_source/30"
    assert "album_complete" in await h.events(post)


async def test_album_parts_arriving_slowly_still_form_one_album(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 40, caption="آلبوم", media="photo", media_group_id="B"))
    await h.rt.worker.cycle()
    h.clock.advance(1.5)  # inside the window
    await h.deliver(h.u.post(h.source(), 41, media="photo", media_group_id="B"))
    await h.rt.worker.cycle()
    assert h.destination() == []  # still buffered
    await h.run()
    assert h.tg.methods(DEST_ID) == ["sendMediaGroup"]
    assert len(h.destination()) == 2


async def test_redelivered_album_part_is_not_added_twice(ready: Harness) -> None:
    h = ready
    first = h.u.post(h.source(), 50, caption="x", media="photo", media_group_id="C")
    second = h.u.post(h.source(), 51, media="photo", media_group_id="C")
    await h.deliver(first, second, first)
    await h.run()
    post = await h.post(SOURCE_ID, 50)
    assert len(post.media) == 2
    assert len(h.destination()) == 2


async def test_document_album_is_grouped_by_its_own_type(ready: Harness) -> None:
    h = ready
    await _album(h, h.source(), [60, 61], group="D", kinds=["document", "document"])
    await h.run()
    assert h.tg.methods(DEST_ID) == ["sendMediaGroup"]


async def test_a_late_album_part_after_publishing_is_not_reposted(ready: Harness) -> None:
    h = ready
    await _album(h, h.source(), [70, 71], group="E")
    await h.run()
    assert len(h.destination()) == 2
    await h.deliver(h.u.post(h.source(), 72, media="photo", media_group_id="E"))
    await h.run()
    assert len(h.destination()) == 2  # nothing re-sent
    post = await h.post(SOURCE_ID, 70)
    assert (post.meta or {}).get("late_parts")
    assert any("آلبوم" in m.get("text", "") for m in h.tg.sent(OWNER))  # the owner is told


# ------------------------------------------------------------------ 6. links


async def test_private_source_links_use_t_me_c(ready: Harness) -> None:
    h = ready
    h.tg.add_channel(PRIVATE_ID, None, "Private Rap")
    assert "✅" in (await h.command(OWNER, f"/addsourcechannel {PRIVATE_ID}"))[0]
    private = h.tg.chats[PRIVATE_ID]
    await h.deliver(h.u.post(private, 12, text="خبر از کانال خصوصی"))
    await h.run()
    post = await h.post(PRIVATE_ID, 12)
    assert post.source_message_url == "https://t.me/c/4444444444/12"
    text = h.destination()[-1]["text"]
    assert "📰 منبع: Private Rap" in text  # no username: attributed by name
    assert "🔗 پست اصلی: https://t.me/c/4444444444/12" in text


async def test_public_link_and_no_link_when_turned_off(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source add_source_link off")
    await h.deliver(h.u.post(h.source(), 13, text="بدون لینک"))
    await h.run()
    post = await h.post(SOURCE_ID, 13)
    assert post.source_message_url == "https://t.me/rap_source/13"  # stored anyway
    text = h.destination()[-1]["text"]
    assert "🔗" not in text and "📰 منبع: @rap_source" in text  # attribution is never removed


# ------------------------------------------------------------------ 7. caption limit


def _footer_of(caption: str) -> str:
    return caption[caption.index("📰") :]


async def test_caption_that_fits_exactly_is_one_message(ready: Harness) -> None:
    h = ready
    # find the longest caption that still fits with the attribution: 1024 after parsing
    await h.deliver(h.u.post(h.source(), 80, caption="ا", media="photo"))
    await h.run()
    footer_len = utf16_len(h.destination()[-1]["caption"]) - 1
    room = 1024 - footer_len
    await h.deliver(h.u.post(h.source(), 81, caption="ب" * room, media="photo"))
    await h.run()
    last = h.destination()[-1]
    assert utf16_len(last["caption"]) == 1024
    assert last["caption"].startswith("ب" * room)
    assert h.tg.methods(DEST_ID)[-1] == "sendPhoto"


async def test_long_caption_goes_to_a_separate_text(ready: Harness) -> None:
    h = ready
    long_text = "متن بلند خبر رپ " * 120  # ~1900 characters
    await h.deliver(h.u.post(h.source(), 82, caption=long_text, media="photo"))
    await h.run()
    photo, text = h.destination()
    assert utf16_len(photo["caption"]) <= 1024
    assert "📰 منبع: @rap_source" in photo["caption"]  # attribution is never cut
    assert long_text.strip() in text["text"]  # the whole text, in one message
    assert "📰 منبع: @rap_source" in text["text"] and "🔗 پست اصلی" in text["text"]
    assert text["reply_to"] == photo["message_id"]


async def test_long_caption_truncated_keeps_link_and_attribution(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/destination caption_overflow truncate")
    long_text = "خبر " * 600
    await h.deliver(h.u.post(h.source(), 83, caption=long_text, media="photo"))
    await h.run()
    sent = h.destination()
    assert len(sent) == 1
    caption = sent[0]["caption"]
    assert utf16_len(caption) <= 1024
    assert "…" in caption
    footer = _footer_of(caption)
    assert "📰 منبع: @rap_source" in footer and "https://t.me/rap_source/83" in footer
    assert "📢 اخبار رپ فارسی" in footer and "@rap_dest" in footer


async def test_text_over_4096_is_split_with_the_footer_whole_at_the_end(ready: Harness) -> None:
    h = ready
    long_text = "\n".join(f"خط شمارهٔ {i} از یک خبر بسیار بلند" for i in range(300))
    await h.deliver(h.u.post(h.source(), 84, text=long_text))
    await h.run()
    sent = h.destination()
    assert len(sent) >= 2
    assert all(utf16_len(m["text"]) <= 4096 for m in sent)
    assert "📰 منبع" not in sent[0]["text"]
    assert "📰 منبع: @rap_source" in sent[-1]["text"] and "@rap_dest" in sent[-1]["text"]
    for message in sent:
        parse_html(message["html"])  # every chunk is valid HTML on its own


# ------------------------------------------------------------------ 8. no duplicates


async def test_a_redelivered_update_makes_no_duplicate(ready: Harness) -> None:
    h = ready
    update = h.u.post(h.source(), 90, text="انتشار آلبوم")
    await h.deliver(update, update)
    await h.run()
    await h.deliver(update)
    await h.run()
    assert len(h.destination()) == 1
    assert len([p for p in await h.posts() if p.chat_id == SOURCE_ID]) == 1


async def test_same_message_under_a_new_update_id_makes_no_duplicate(ready: Harness) -> None:
    h = ready
    first = h.u.post(h.source(), 91, text="کنسرت جدید")
    again = dict(first, update_id=first["update_id"] + 500)
    await h.deliver(first)
    await h.run()
    await h.deliver(again)
    await h.run()
    assert len(h.destination()) == 1
    post = await h.post(SOURCE_ID, 91)
    assert "redelivered" in await h.events(post)


async def test_the_same_news_from_two_sources_is_published_once(ready: Harness) -> None:
    h = ready
    h.tg.add_channel(SOURCE2_ID, "rap_two", "Rap Two")
    await h.command(OWNER, "/addsourcechannel @rap_two")
    text = "آلبوم جدید این رپر امشب ساعت ۲۲ منتشر می‌شود و شامل دوازده ترک است"
    await h.deliver(h.u.post(h.source(), 92, text=text))
    await h.run()
    await h.deliver(h.u.post(h.tg.chats[SOURCE2_ID], 7, text=text.replace("ی", "ي") + " 🔥"))
    await h.run()
    assert len(h.destination()) == 1
    second = await h.post(SOURCE2_ID, 7)
    assert second.processing_status == "ignored_duplicate"
    assert second.duplicate_of == (await h.post(SOURCE_ID, 92)).id


async def test_crash_after_the_send_is_never_resent(ready: Harness) -> None:
    h = ready
    h.tg.uncertain_next("sendMessage")  # Telegram may have posted it: the answer was lost
    await h.deliver(h.u.post(h.source(), 93, text="خبر"))
    await h.run(horizon=3600)
    post = await h.post(SOURCE_ID, 93)
    assert post.processing_status == "uncertain"
    assert h.tg.methods(DEST_ID) == ["sendMessage"]  # tried once, never again
    assert any("معلوم نیست" in m.get("text", "") for m in h.tg.sent(OWNER))


# ------------------------------------------------------------------ 9. no loops


async def test_destination_posts_are_never_processed(ready: Harness) -> None:
    h = ready
    dest = h.tg.chats[DEST_ID]
    await h.deliver(h.u.post(dest, 5, text="پست مقصد"), h.u.post(dest, 5, text="ویرایش", edit=True))
    await h.run()
    assert [p for p in await h.posts() if p.chat_id == DEST_ID] == []
    assert h.destination() == []


async def test_own_messages_and_forwards_of_them_are_ignored(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 100, text="خبر اول"))
    await h.run()
    sent = h.destination()[0]
    # the source forwards the bot's own destination post back
    origin = {"type": "channel", "chat": h.tg.chats[DEST_ID], "message_id": sent["message_id"],
              "date": 1}  # fmt: skip
    await h.deliver(h.u.post(h.source(), 101, text="خبر اول", forward_origin=origin))
    # a post the bot itself made (its id is in bot_messages) arrives as an update
    own = h.u.post(h.tg.chats[DEST_ID], sent["message_id"], text="خبر اول")
    own["channel_post"]["from"] = {"id": BOT_ID, "is_bot": True, "first_name": "bot"}
    await h.deliver(own)
    await h.run()
    assert len(h.destination()) == 1
    loop = await h.post(SOURCE_ID, 101)
    assert loop.processing_status == "ignored_loop"


async def test_unregistered_and_inactive_channels_are_ignored(ready: Harness) -> None:
    h = ready
    stranger = h.tg.add_channel(-1009999999999, "random_chan", "Random")
    await h.deliver(h.u.post(stranger, 1, text="hello"))
    await h.run()
    assert h.destination() == []
    assert any("ثبت نشده" in m.get("text", "") or "random_chan" in m.get("text", "")
               for m in h.tg.sent(OWNER))  # fmt: skip
    await h.command(OWNER, "/removesourcechannel @rap_source")
    await h.deliver(h.u.post(h.source(), 2, text="after removal"))
    await h.run()
    assert h.destination() == []


async def test_media_failure_keeps_the_text(ready: Harness) -> None:
    h = ready
    h.tg.fail_next("sendPhoto", TelegramNotSent("400", code=400,
                   description="Bad Request: wrong file identifier/HTTP URL specified"))  # fmt: skip
    await h.deliver(h.u.post(h.source(), 110, caption="خبر با عکس", media="photo"))
    await h.run()
    sent = h.destination()
    assert len(sent) == 1 and "خبر با عکس" in sent[0]["text"]
    post = await h.post(SOURCE_ID, 110)
    assert post.processing_status == "published"
    assert (post.meta or {}).get("media_failed")
    assert any("رسانه" in m.get("text", "") for m in h.tg.sent(OWNER))


async def test_protected_content_media_is_not_reuploaded(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 111, caption="محافظت‌شده", media="video",
                             has_protected_content=True))  # fmt: skip
    await h.run()
    assert h.tg.methods(DEST_ID) == ["sendMessage"]
    assert "محافظت‌شده" in h.destination()[0]["text"]
