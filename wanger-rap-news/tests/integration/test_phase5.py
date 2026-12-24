"""Phase 5 end to end (docs/DECISIONS.md D-42 … D-46): review levels per category (a semi-automatic
post goes out after the delay unless an admin rejects it; manual; the sensitive lock), /correct
(edit in place, the channel's fallback, delete within and after 48 hours, a note), the daily
brief «🎤 Wanger Persian Rap Daily», the weekly report, /analytics and /sourcehealth.
FakeTelegram and the fake clock — no network, no real AI. Every test runs on SQLite and, when
configured, on PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.conftest import ADMIN2, DEST_ID, OWNER, SOURCE_ID, STRANGER, Harness, make_harness
from tests.fakes import bad_request, rss
from tests.integration.test_intelligence import rows
from tests.integration.test_rap import tuned
from tests.integration.test_source_admin import said
from tests.integration.test_sources import FEED, add_source, item, later
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Correction, SystemLog, TelegramPost
from wanger_rapnews.storage.repositories import short_id

#: «جنجال»: the controversy category, semi-automatic in pipeline.yaml
CONTROVERSY = "جنجال تازه میان دو رپر بعد از یک مصاحبه"
#: 21:00 in Tehran (UTC+3:30) on the fake clock's first day, 2026-12-21 (30 Azar 1405)
TEHRAN_21 = datetime(2026, 12, 21, 17, 30, tzinfo=UTC)
NEWS = (
    "آلبوم تازهٔ یک رپر ایرانی امروز منتشر شد",
    "کنسرت رپ فارسی ماه آینده در تهران برگزار می‌شود",
    "موزیک ویدیوی تازه با همکاری دو تهیه‌کننده آماده شد",
)


def card_texts(h: Harness, user_id: int = OWNER) -> list[str]:
    return [
        m.get("text", "")
        for m in h.tg.sent(user_id)
        if m.get("text", "").startswith("🕵️ پست منتظر تأیید")
    ]


async def published(h: Harness, message_id: int, text: str) -> TelegramPost:
    h.u.date = int(h.clock.now().timestamp())
    await h.deliver(h.u.post(h.source(), message_id, text=text))
    await h.run()
    post = await h.post(SOURCE_ID, message_id)
    assert post.processing_status == "published", (post.processing_status, post.review)
    return post


async def correct(h: Harness, args: str) -> list[str]:
    h.u.date = int(h.clock.now().timestamp())
    return await h.command(OWNER, f"/correct {args}")


# ------------------------------------------------------------------ review levels (D-42)


async def test_a_semi_post_waits_for_a_veto_then_goes_out_by_itself(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 10, text=CONTROVERSY))
    await h.run()
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "pending_review"
    assert post.review is not None and post.review["reasons"] == ["category_semi:controversy"]
    assert post.auto_approve_at is not None
    assert post.auto_approve_at - h.clock.now() > timedelta(minutes=29)
    (card,) = card_texts(h)
    assert "⏳ نیمه‌خودکار" in card and "جنجال" in card
    assert h.destination() == []

    later = post.auto_approve_at
    h.clock.current = later - timedelta(minutes=1)
    await h.run()
    assert h.destination() == []  # not yet
    h.clock.current = later + timedelta(seconds=30)
    await h.run()
    (sent,) = h.destination()
    assert "جنجال" in sent["text"] and "📰 منبع" in sent["text"]
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "published" and post.auto_approve_at is None
    assert post.review is not None and (post.review["decision"], post.review["by"]) == (
        "approved",
        "auto",
    )
    assert "approved_semi_auto" in await h.events(post)
    assert said([m.get("text", "") for m in h.tg.sent(OWNER)], "⏳ نیمه‌خودکار", short_id(post.id))
    h.clock.advance(3600)
    await h.run()
    assert len(h.destination()) == 1  # golden rule 6


async def test_a_rejected_or_approved_semi_post_is_decided_by_the_admin(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 11, text=CONTROVERSY))
    await h.deliver(h.u.post(h.source(), 12, text="جنجال دیگری میان دو گروه رپ فارسی پس از کنسرت"))
    await h.run()
    first, second = await h.post(SOURCE_ID, 11), await h.post(SOURCE_ID, 12)
    assert "❌" in (await h.command(OWNER, f"/reject {short_id(first.id)}"))[0]
    await h.command(OWNER, f"/approve {short_id(second.id)}")
    assert len(h.destination()) == 1  # the ✅ publishes at once
    h.clock.advance(31 * 60)
    await h.run()
    (sent,) = h.destination()
    assert "گروه رپ" in sent["text"]
    first = await h.post(SOURCE_ID, 11)
    assert first.processing_status == "rejected"
    assert "approved_semi_auto" not in await h.events(first)
    assert "approved_semi_auto" not in await h.events(await h.post(SOURCE_ID, 12))


async def test_review_levels_change_but_sensitive_categories_stay_manual(ready: Harness) -> None:
    h = ready
    listing = (await h.command(OWNER, "/review"))[0]
    assert "سطح بازبینی دسته‌ها" in listing and "🔒" in listing
    assert "جنجال" in listing and "نیمه‌خودکار" in listing
    locked = (await h.command(OWNER, "/review death automatic"))[0]
    assert "🔒" in locked and "قانون طلایی ۸" in locked
    assert "❌" in (await h.command(OWNER, "/review nothing manual"))[0]
    assert "❌" in (await h.command(OWNER, "/review diss sometimes"))[0]
    assert (await h.command(STRANGER, "/review diss automatic"))[0] == ACCESS_DENIED

    changed = (await h.command(OWNER, "/review diss manual"))[0]
    assert "✍️" in changed
    await h.deliver(h.u.post(h.source(), 13, text="دیس‌ترک تازه یک رپر علیه رپر دیگر پخش شد"))
    await h.run()
    post = await h.post(SOURCE_ID, 13)
    assert post.processing_status == "pending_review"
    assert post.review is not None and "category_manual:diss" in post.review["reasons"]
    h.clock.advance(6 * 3600)
    await h.run()
    assert h.destination() == []  # manual: only an admin's ✅

    await h.command(OWNER, "/review diss reset")
    await h.command(OWNER, "/review default semi")
    h.u.date = int(h.clock.now().timestamp())
    await h.deliver(h.u.post(h.source(), 14, text="آلبوم تازهٔ یک رپر ایرانی امشب منتشر شد"))
    await h.run()
    post = await h.post(SOURCE_ID, 14)
    assert post.review is not None and post.review["reasons"][0].startswith("category_semi:")


# ------------------------------------------------------------------ /correct (D-43)


async def test_correct_edit_rewrites_the_published_message(ready: Harness) -> None:
    h = ready
    post = await published(h, 20, "کنسرت رپ فارسی جمعه در تهران برگزار می‌شود")
    (original,) = h.destination()
    sid = short_id(post.id)
    replies = await correct(
        h, f"{sid} edit کنسرت شنبه است\n\nکنسرت رپ فارسی شنبه در تهران برگزار می‌شود"
    )
    assert said(replies, "✏️", "ویرایش شد"), replies
    (shown,) = h.destination()  # the same message, edited: nothing new in the channel
    assert shown["message_id"] == original["message_id"] and shown.get("edited")
    assert "شنبه" in shown["text"] and "جمعه" not in shown["text"]
    assert "📰 منبع" in shown["text"]  # golden rule 4
    (row,) = await rows(h, Correction)
    assert (row.kind, row.status, row.admin_id) == ("edit", "done", OWNER)
    assert said(await h.command(OWNER, "/corrections"), "ویرایش", sid)
    events = await h.events(await h.post(SOURCE_ID, 20))
    assert "correction_requested" in events and "correction_done" in events

    # the source edits it later: the admin's corrected text stays, the admins are told
    h.u.date = int(h.clock.now().timestamp())
    await h.deliver(h.u.post(h.source(), 20, text="کنسرت رپ فارسی یکشنبه برگزار می‌شود", edit=True))
    await h.run()
    (shown,) = h.destination()
    assert "شنبه در تهران" in shown["text"] and "یکشنبه" not in shown["text"]
    assert said([m.get("text", "") for m in h.tg.sent(OWNER)], "متنِ اصلاح‌شدهٔ ادمین", sid)


async def test_a_refused_edit_falls_back_as_the_channel_says(ready: Harness) -> None:
    h = ready
    post = await published(h, 21, "آلبوم تازه ده قطعه دارد و هفتهٔ بعد پخش می‌شود")
    (original,) = h.destination()
    sid = short_id(post.id)
    # the shipped setting, edit_fallback = log: nothing is published, the admin is told
    h.tg.fail_next("editMessageText", bad_request("message can't be edited"))
    replies = await correct(h, f"{sid} edit آلبوم تازه یازده قطعه دارد و هفتهٔ بعد پخش می‌شود")
    assert said(replies, "edit_fallback = log"), replies
    assert len(h.destination()) == 1

    # edit_fallback = correction: «⚠️ اصلاح خبر» with the right text, under the news
    await h.command(OWNER, "/destination edit_fallback correction")
    h.tg.fail_next("editMessageText", bad_request("message can't be edited"))
    replies = await correct(h, f"{sid} edit آلبوم تازه دوازده قطعه دارد و هفتهٔ بعد پخش می‌شود")
    assert said(replies, "«⚠️ اصلاح خبر» با متن درست"), replies
    first, note = h.destination()
    assert first["message_id"] == original["message_id"] and not first.get("edited")
    assert "اصلاح خبر" in note["text"] and "دوازده" in note["text"]
    assert "📰 منبع" in note["text"] and note.get("reply_to") == original["message_id"]
    statuses = [(r.kind, r.status) for r in await rows(h, Correction)]
    assert statuses == [("edit", "fallback"), ("edit", "fallback")]


async def test_delete_within_48_hours_removes_the_news_for_good(ready: Harness) -> None:
    h = ready
    post = await published(h, 22, "خبر نادرست دربارهٔ لغو یک کنسرت رپ")
    (original,) = h.destination()
    sid = short_id(post.id)
    replies = await correct(h, f"{sid} delete منبع خبرش را پس گرفت")
    assert said(replies, "🗑", "پاک شد"), replies
    assert h.destination() == [] and (DEST_ID, original["message_id"]) in h.tg.deleted
    post = await h.post(SOURCE_ID, 22)
    assert post.withdrawn_at is not None
    (row,) = await rows(h, Correction)
    assert (row.kind, row.status, row.text) == ("delete", "done", "منبع خبرش را پس گرفت")

    # the source edits it later: nothing is edited or sent again
    await h.deliver(h.u.post(h.source(), 22, text="خبر لغو کنسرت رپ (به‌روزشده)", edit=True))
    await h.run()
    assert "editMessageText" not in h.tg.methods(DEST_ID) and h.destination() == []
    assert said(await correct(h, f"{sid} edit متن تازه"), "پس گرفته")


async def test_delete_after_48_hours_is_a_withdrawal_note(ready: Harness) -> None:
    h = ready
    post = await published(h, 23, "تاریخ پخش آلبوم تازه اعلام شد")
    (original,) = h.destination()
    h.clock.advance(49 * 3600)
    replies = await correct(h, f"{short_id(post.id)} delete")
    assert said(replies, "۴۸ ساعت"), replies
    assert h.tg.deleted == []
    _, note = h.destination()
    assert "این خبر از سوی کانال پس گرفته شد" in note["text"]
    assert note.get("reply_to") == original["message_id"] and "📰 منبع" in note["text"]
    assert (await h.post(SOURCE_ID, 23)).withdrawn_at is not None
    (row,) = await rows(h, Correction)
    assert (row.status, row.error) == ("fallback", "older_than_48h")


async def test_a_note_goes_under_the_news_with_its_source(ready: Harness) -> None:
    h = ready
    post = await published(h, 24, "تور کنسرت یک رپر از ماه آینده شروع می‌شود")
    (original,) = h.destination()
    replies = await correct(h, f"{short_id(post.id)} تور از دو ماه دیگر شروع می‌شود")
    assert said(replies, "⚠️", "منتشر شد"), replies
    first, note = h.destination()
    assert first.get("edited") is None or not first.get("edited")
    assert "اصلاح خبر" in note["text"] and "دو ماه دیگر" in note["text"]
    assert "📰 منبع" in note["text"] and note.get("reply_to") == original["message_id"]
    (row,) = await rows(h, Correction)
    assert (row.kind, row.status) == ("note", "done")


async def test_correct_refuses_unpublished_news_and_bad_input(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 25, text=CONTROVERSY))
    await h.run()
    pending = await h.post(SOURCE_ID, 25)
    sid = short_id(pending.id)
    assert said(await correct(h, f"{sid} edit متن"), "منتشر نشده")
    assert said(await correct(h, ""), "اصلاح یک خبر منتشرشده")
    assert said(await correct(h, f"{sid} edit"), "اصلاح یک خبر منتشرشده")
    assert said(await correct(h, f"{sid} edit {'ب' * 3001}"), "بلندتر")
    assert said(await correct(h, "zzzz edit متن"), "")  # a bad id: a Persian error
    assert await rows(h, Correction) == []
    assert (await h.command(STRANGER, f"/correct {sid} delete"))[0] == ACCESS_DENIED


# ------------------------------------------------------------------ the daily brief (D-44)


@pytest.fixture
async def hd(db: Database, cfg: AppConfig) -> AsyncIterator[Harness]:
    """A harness whose brief needs two news (the shipped config: three)."""
    h = make_harness(db, tuned(cfg, "daily", min_items=2))
    await h.rt.start()
    await h.setup_channels()
    yield h
    await h.rt.close()


def briefs(h: Harness) -> list[dict[str, Any]]:
    return [m for m in h.destination() if m.get("text", "").startswith("🎤 Wanger")]


async def test_the_daily_brief_lists_the_days_news_once(ready: Harness) -> None:
    h = ready
    for n, text in enumerate(NEWS):
        await published(h, 30 + n, text)
    ids = [m["message_id"] for m in h.destination()]
    await h.rt.scheduler.tick()  # 15:30 in Tehran: not yet
    assert briefs(h) == []

    h.clock.current = TEHRAN_21 + timedelta(minutes=1)
    await h.rt.scheduler.tick()
    (brief,) = briefs(h)
    assert brief["text"].startswith("🎤 Wanger Persian Rap Daily\n۳۰ آذر ۱۴۰۵")
    for message_id, text in zip(ids, NEWS, strict=True):
        assert f'<a href="https://t.me/rap_dest/{message_id}">' in brief["html"]
        assert text[:20] in brief["text"]
    assert brief["text"].count("📰 @rap_source") == 3 and "📌" in brief["text"]
    assert "۱." in brief["text"] and "۳." in brief["text"]

    await h.rt.scheduler.tick()
    h.clock.advance(3600)
    await h.rt.scheduler.tick()
    assert len(briefs(h)) == 1  # once a day
    preview = (await h.command(OWNER, "/daily preview"))[0]
    assert "پیش‌نمایش" in preview or "کمتر از" in preview
    assert "قبلاً منتشر شده" in (await h.command(OWNER, "/daily send"))[0]
    assert len(briefs(h)) == 1  # the same day's key: never twice

    # the next day: the news since the last brief only — none, so no brief
    h.clock.current = TEHRAN_21 + timedelta(days=1, minutes=1)
    await h.rt.scheduler.tick()
    assert len(briefs(h)) == 1


async def test_too_few_news_means_no_brief_and_withdrawn_news_is_left_out(hd: Harness) -> None:
    h = hd
    first = await published(h, 40, NEWS[0])
    await published(h, 41, NEWS[1])
    preview = (await h.command(OWNER, "/daily preview"))[0]
    assert "پیش‌نمایش گزارش روزانهٔ کانال فارسی" in preview and NEWS[0][:20] in preview
    assert briefs(h) == []  # a preview sends nothing

    await correct(h, f"{short_id(first.id)} delete")
    assert said(await h.command(OWNER, "/daily"), "کمتر از")
    h.clock.current = TEHRAN_21 + timedelta(minutes=5)
    await h.rt.scheduler.tick()
    assert briefs(h) == []
    assert "daily_skipped" in [entry.event for entry in await rows(h, SystemLog)]


async def test_the_admins_switch_stops_the_brief(hd: Harness) -> None:
    h = hd
    for n, text in enumerate(NEWS[:2]):
        await published(h, 45 + n, text)
    assert said(await h.command(OWNER, "/settings daily off"), "daily", "خاموش")
    h.clock.current = TEHRAN_21 + timedelta(minutes=5)
    await h.rt.scheduler.tick()
    assert briefs(h) == []
    await h.command(OWNER, "/settings daily on")
    await h.rt.scheduler.tick()
    assert len(briefs(h)) == 1


# ------------------------------------------------------------------ reports (D-45, D-46)


async def test_the_weekly_report_goes_to_the_admins_once(ready: Harness) -> None:
    h = ready
    await published(h, 50, NEWS[0])
    # 2026-12-25 is a Friday (weekday 5); 20:00 in Tehran = 16:30 UTC
    h.clock.current = datetime(2026, 12, 25, 16, 31, tzinfo=UTC)
    before = {admin: len(h.tg.sent(admin)) for admin in (OWNER, ADMIN2)}
    await h.rt.scheduler.tick()
    for admin in (OWNER, ADMIN2):
        new = [m.get("text", "") for m in h.tg.sent(admin)[before[admin] :]]
        assert said(new, "🗓 گزارش هفتگی", "منتشرشده: ۱ خبر"), new
    sent = {admin: len(h.tg.sent(admin)) for admin in (OWNER, ADMIN2)}
    await h.rt.scheduler.tick()
    h.clock.advance(3600)
    await h.rt.scheduler.tick()
    assert {admin: len(h.tg.sent(admin)) for admin in (OWNER, ADMIN2)} == sent  # once a week
    assert said(await h.command(OWNER, "/weekly"), "🗓 گزارش هفتگی", "سلامت منابع")
    assert h.destination()[-1].get("text", "").startswith("🎤") is False  # never a channel


async def test_analytics_and_source_health(ready: Harness) -> None:
    h = ready
    await published(h, 60, NEWS[0])
    await published(h, 61, NEWS[1])
    report = (await h.command(OWNER, "/analytics"))[0]
    assert "📈 آمار ۷ روز گذشته" in report and "منتشرشده: ۲ خبر" in report
    assert "@rap_dest" in report and "بازبینی" in report
    assert said(await h.command(OWNER, "/analytics 30"), "۳۰ روز")
    assert said(await h.command(OWNER, "/analytics ۹۰۰"), "۹۰ روز")  # capped
    assert said(await h.command(OWNER, "/analytics many"), "تعداد روزها")

    health = (await h.command(OWNER, "/sourcehealth"))[0]
    assert "🩺 سلامت منابع" in health and "✅ @rap_source" in health
    h.clock.advance(8 * 86400)
    health = (await h.command(OWNER, "/sourcehealth"))[0]
    assert "💤 @rap_source" in health and "نیاز به توجه" in health


async def test_source_health_warns_about_a_failing_site(db: Database, cfg: AppConfig) -> None:
    h = make_harness(db, cfg, ai=FakeAIProvider())
    await h.rt.start()
    try:
        await h.setup_channels()
        source_id = await add_source(h, name="Broken Feed")
        h.web.add(FEED, "nope", status=500)
        for _ in range(3):
            await h.collect()
            later(h, 120)
        health = (await h.command(OWNER, "/sourcehealth"))[0]
        assert "⚠️ Broken Feed" in health and "خطای پشت‌سرهم" in health, health
        assert source_id
        h.web.add(FEED, rss(item(h, 1, "خبر", "متن")), content_type="application/rss+xml")
    finally:
        await h.rt.close()


# ------------------------------------------------------------------ articles (D-42, D-43)


@pytest.fixture
async def hw(db: Database, cfg: AppConfig) -> AsyncIterator[Harness]:
    """A harness with the Persian destination, the fake AI and an RSS source (baseline read)."""
    h = make_harness(db, cfg, ai=FakeAIProvider())
    await h.rt.start()
    await h.setup_channels()
    h.web.add(
        FEED, rss(item(h, 1, "خبر قدیمی", "متن خبر قدیمی")), content_type="application/rss+xml"
    )
    await add_source(h)
    await h.collect()  # the baseline: nothing is published (D-16)
    yield h
    await h.rt.close()


async def test_a_semi_article_goes_out_after_the_delay_and_can_be_corrected(hw: Harness) -> None:
    h = hw
    title = "جنجال تازه در رپ فارسی پس از یک مصاحبه"
    h.web.add(
        FEED,
        rss(item(h, 2, title, "دو رپر بعد از یک مصاحبه در شبکه‌ها به هم جواب دادند."),
            item(h, 1, "خبر قدیمی", "متن خبر قدیمی")),
        content_type="application/rss+xml",
    )  # fmt: skip
    later(h, 31)
    await h.collect()
    (article,) = [a for a in await h.articles() if a.title == title]
    assert article.status == "pending_review", article.status_reason
    assert article.review is not None and article.review["reasons"] == ["category_semi:controversy"]
    assert h.destination() == []
    assert any("⏳ نیمه‌خودکار" in m.get("text", "") for m in h.tg.sent(OWNER))

    h.clock.advance(31 * 60)
    await h.run()
    (sent,) = h.destination()
    (article,) = [a for a in await h.articles() if a.title == title]
    assert article.status == "published" and "approved_semi_auto" in await h.article_events(article)

    sid = short_id(article.id)
    replies = await correct(h, f"{sid} edit تیتر درست خبر\n\nدو رپر پس از یک مصاحبه پاسخ دادند.")
    assert said(replies, "ویرایش شد"), replies
    (shown,) = h.destination()
    assert shown.get("edited") and "تیتر درست خبر" in shown["text"]
    assert "📰 منبع: News Example" in shown["text"]  # golden rule 4

    replies = await correct(h, f"{sid} نام یکی از دو رپر در خبر اول اشتباه بود")
    assert said(replies, "منتشر شد"), replies
    _, note = h.destination()
    assert "اصلاح خبر" in note["text"] and note.get("reply_to") == sent["message_id"]
    assert "📰 منبع: News Example" in note["text"]
