"""Acceptance 10–13: edits follow the source's setting, require_review → /pending → /approve,
/pause stops publishing while processing goes on, and every post has a complete log. Also the
human gate for sensitive news and for AI modes without a provider."""

from __future__ import annotations

from typing import Any

from tests.conftest import ADMIN2, DEST_ID, OWNER, SOURCE_ID, Harness
from wanger_rapnews.storage.repositories import short_id


def _cards(h: Harness, user_id: int) -> list[dict[str, Any]]:
    """Review cards (a message with ✅ / ❌ buttons) the bot sent to this admin."""
    return [
        m
        for m in h.tg.sent(user_id)
        if (m.get("reply_markup") or {}).get("inline_keyboard")
        and m.get("text", "").startswith(("🕵️ پست منتظر تأیید", "✏️ ویرایش حساس"))
    ]


def _button(card: dict[str, Any], prefix: str) -> str:
    for row in card["reply_markup"]["inline_keyboard"]:
        for button in row:
            if button["callback_data"].startswith(prefix):
                return str(button["callback_data"])
    raise AssertionError(f"no {prefix} button")


# ------------------------------------------------------------------ 10. edits


async def test_edit_updates_the_destination_by_default(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 10, text="آلبوم فردا منتشر می‌شود"))
    await h.run()
    original = h.destination()[0]
    await h.deliver(h.u.post(h.source(), 10, text="آلبوم امشب منتشر می‌شود", edit=True))
    await h.run()
    assert len(h.destination()) == 1  # edited, not re-posted
    edited = h.tg.messages[DEST_ID][original["message_id"]]
    assert edited.get("edited") and "امشب" in edited["text"] and "📰 منبع" in edited["text"]
    post = await h.post(SOURCE_ID, 10)
    assert post.content_version == 2
    assert "edit_applied" in await h.events(post)


async def test_caption_edit_of_an_album_edits_the_captioned_item(ready: Harness) -> None:
    h = ready
    for mid, caption in ((20, None), (21, "کاور آلبوم")):
        await h.deliver(h.u.post(h.source(), mid, caption=caption, media="photo",
                                 media_group_id="G"))  # fmt: skip
    await h.run()
    captioned = next(m for m in h.destination() if m.get("caption"))
    await h.deliver(h.u.post(h.source(), 21, caption="کاور نهایی آلبوم", media="photo",
                             media_group_id="G", edit=True))  # fmt: skip
    await h.run()
    assert h.tg.methods(DEST_ID).count("editMessageCaption") == 1
    assert "کاور نهایی" in h.tg.messages[DEST_ID][captioned["message_id"]]["caption"]


async def test_edit_ignored_when_the_source_says_ignore(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source edit_behavior ignore")
    await h.deliver(h.u.post(h.source(), 11, text="متن اول"))
    await h.run()
    await h.deliver(h.u.post(h.source(), 11, text="متن دوم", edit=True))
    await h.run()
    assert "editMessageText" not in h.tg.methods(DEST_ID)
    assert "متن اول" in h.destination()[0]["text"]
    post = await h.post(SOURCE_ID, 11)
    assert post.text == "متن اول"  # the published version stays the stored one
    assert "edit_ignored" in await h.events(post)


async def test_edit_creates_a_correction_when_asked(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source edit_behavior create_correction")
    await h.deliver(h.u.post(h.source(), 12, text="کنسرت در تهران"))
    await h.run()
    await h.deliver(h.u.post(h.source(), 12, text="کنسرت در شیراز", edit=True))
    await h.run()
    first, correction = h.destination()
    assert "کنسرت در تهران" in first["text"]  # the original stays
    assert correction["text"].startswith("⚠️ اصلاح خبر")
    assert "شیراز" in correction["text"] and "📰 منبع: @rap_source" in correction["text"]
    assert correction["reply_to"] == first["message_id"]


async def test_edit_before_publishing_publishes_only_the_new_text(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 13, text="نسخهٔ اول"))
    await h.run()
    await h.deliver(h.u.post(h.source(), 13, text="نسخهٔ دوم", edit=True))
    await h.run()
    await h.command(OWNER, "/resume")
    await h.run()
    sent = h.destination()
    assert len(sent) == 1 and "نسخهٔ دوم" in sent[0]["text"]


async def test_sensitive_edit_waits_for_a_human(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 14, text="آلبوم جدید منتشر شد"))
    await h.run()
    await h.deliver(h.u.post(h.source(), 14, text="خواننده بازداشت شد", edit=True))
    await h.run()
    assert "editMessageText" not in h.tg.methods(DEST_ID)
    cards = [m for m in h.tg.sent(OWNER) if "ویرایش حساس" in m.get("text", "")]
    assert len(cards) == 1
    await h.click(OWNER, _button(cards[0], "ed:a:"), cards[0])
    await h.run()
    assert "بازداشت" in h.destination()[0]["text"]


async def test_edit_failure_follows_the_fallback_setting(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/destination edit_fallback correction")
    await h.deliver(h.u.post(h.source(), 15, text="یک"))
    await h.run()
    h.tg.messages[DEST_ID].clear()  # the destination message is gone (deleted by hand)
    await h.deliver(h.u.post(h.source(), 15, text="دو", edit=True))
    await h.run()
    sent = h.destination()
    assert len(sent) == 1 and sent[0]["text"].startswith("⚠️ اصلاح خبر")


# ------------------------------------------------------------------ 11. review


async def test_require_review_then_pending_then_approve(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source require_review on")
    await h.deliver(h.u.post(h.source(), 30, text="تک‌آهنگ تازه"))
    await h.run()
    post = await h.post(SOURCE_ID, 30)
    assert post.processing_status == "pending_review"
    assert h.destination() == []
    assert len(_cards(h, OWNER)) == 1 and len(_cards(h, ADMIN2)) == 1  # every admin gets one
    pending = (await h.command(OWNER, "/pending"))[0]
    sid = short_id(post.id)
    assert sid in pending
    reply = (await h.command(OWNER, f"/approve {sid}"))[0]
    assert "تأیید شد" in reply
    await h.run()
    assert len(h.destination()) == 1 and "تک‌آهنگ تازه" in h.destination()[0]["text"]
    assert (await h.post(SOURCE_ID, 30)).processing_status == "published"
    assert "approved_by_admin" in await h.events(post)


async def test_reject_by_button_never_publishes(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source require_review on")
    await h.deliver(h.u.post(h.source(), 31, text="خبر"))
    await h.run()
    card = _cards(h, ADMIN2)[0]
    replies = await h.click(ADMIN2, _button(card, "rv:r:"), card)
    assert any("رد شد" in r for r in replies)
    assert h.tg.messages[ADMIN2][card["message_id"]]["reply_markup"] == {"inline_keyboard": []}
    await h.run()
    assert h.destination() == []
    assert (await h.post(SOURCE_ID, 31)).processing_status == "rejected"
    again = (await h.command(OWNER, f"/approve {short_id((await h.post(SOURCE_ID, 31)).id)}"))[0]
    assert "منتظر تأیید نیست" in again


async def test_sensitive_news_always_needs_a_human(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 32, text="خبر درگذشت یک رپر"),
                    h.u.post(h.source(), 33, text="Rapper arrested after the show"),
                    h.u.post(h.source(), 34, text="نتیجهٔ فوتبال امشب"))  # fmt: skip
    await h.run()
    assert (await h.post(SOURCE_ID, 32)).processing_status == "pending_review"
    assert (await h.post(SOURCE_ID, 33)).processing_status == "pending_review"
    assert (await h.post(SOURCE_ID, 34)).processing_status == "published"  # not "فوت"
    card = next(c for c in _cards(h, OWNER) if "درگذشت" in c["text"])
    assert "مرگ و درگذشت" in card["text"]


async def test_ai_mode_without_a_provider_goes_to_a_human(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/sourcesettings @rap_source mode rewrite")
    await h.deliver(h.u.post(h.source(), 35, text="آلبوم جدید"))
    await h.run()
    post = await h.post(SOURCE_ID, 35)
    assert post.processing_status == "pending_review"
    assert "ai_unavailable" in (post.review or {}).get("reasons", [])
    await h.command(OWNER, f"/approve {short_id(post.id)}")
    await h.run()
    assert "آلبوم جدید" in h.destination()[0]["text"]  # approved: published as a copy
    assert "📌 وضعیت" not in h.destination()[0]["text"]


# ------------------------------------------------------------------ 12. pause / resume


async def test_pause_stops_publishing_but_not_processing(ready: Harness) -> None:
    h = ready
    assert "متوقف" in (await h.command(OWNER, "/pause"))[0]
    await h.deliver(h.u.post(h.source(), 40, text="خبر یک"), h.u.post(h.source(), 41, text="دو"))
    await h.run()
    assert h.destination() == []
    for mid in (40, 41):
        assert (await h.post(SOURCE_ID, mid)).processing_status == "approved"  # processed
    assert "⏸" in (await h.command(OWNER, "/status"))[0]
    assert "متوقف" in (await h.command(OWNER, "/test"))[0]  # nothing goes out while paused
    reply = (await h.command(OWNER, "/resume"))[0]
    assert "▶️" in reply and "2" in reply
    await h.run()
    assert len(h.destination()) == 2
    assert [m["text"].split("\n")[0] for m in h.destination()] == ["خبر یک", "دو"]


async def test_test_command_posts_to_the_destination(ready: Harness) -> None:
    h = ready
    reply = (await h.command(OWNER, "/test"))[0]
    assert "✅" in reply
    assert len(h.destination()) == 1 and "📢 اخبار رپ فارسی" in h.destination()[0]["text"]


# ------------------------------------------------------------------ 13. full log per post


async def test_every_step_of_a_post_is_logged(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 50, text="کنسرت جدید اعلام شد"))
    await h.run()
    post = await h.post(SOURCE_ID, 50)
    events = await h.events(post)
    for event in ("received", "classified", "approved", "publish_started", "published"):
        assert event in events, events
    assert events.index("received") < events.index("published")
    report = (await h.command(OWNER, f"/post {short_id(post.id)}"))[0]
    assert "وضعیت: منتشرشده" in report
    assert "post sendMessage: sent" in report
    for event in ("received", "classified", "publish_started", "published"):
        assert f" {event}\n" in report + "\n"
    async with h.rt.db.tx() as repos:
        sends = await repos.published.for_post(post.id)
    assert [s.status for s in sends] == ["sent"]
    assert sends[0].destination_message_ids == [h.destination()[0]["message_id"]]


async def test_markdeleted_logs_and_keeps_the_destination(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 60, text="خبر"))
    await h.run()
    reply = (await h.command(OWNER, "/markdeleted https://t.me/rap_source/60"))[0]
    assert reply.startswith("🗑") and "mirror_deletes" in reply
    post = await h.post(SOURCE_ID, 60)
    assert post.source_deleted_at is not None
    assert len(h.destination()) == 1  # deleting from the destination is off by default
    assert "deleteMessages" not in h.tg.methods()
    assert "source_deleted" in await h.events(post)
    bad = (await h.command(OWNER, "/markdeleted https://example.com/x"))[0]
    assert bad.startswith("لینک معتبر نیست")


async def test_markdeleted_mirrors_the_deletion_when_turned_on(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/destination mirror_deletes on")
    await h.deliver(h.u.post(h.source(), 61, caption="آلبوم", media="photo", media_group_id="M"),
                    h.u.post(h.source(), 62, media="photo", media_group_id="M"))  # fmt: skip
    await h.run()
    assert len(h.destination()) == 2
    await h.command(OWNER, "/markdeleted https://t.me/rap_source/62")  # any item of the album
    assert h.destination() == []
    assert "deleteMessages" in h.tg.methods(DEST_ID)


async def test_markdeleted_before_publishing_cancels_the_post(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 63, text="به‌زودی"))
    await h.run()
    await h.command(OWNER, "/markdeleted https://t.me/rap_source/63")
    await h.command(OWNER, "/resume")
    await h.run()
    assert h.destination() == []
    assert (await h.post(SOURCE_ID, 63)).processing_status == "rejected"
