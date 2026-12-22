"""Phase 2: the admins' commands for public sources (spec §8, §11) — /sources, /addsource,
/source, /removesource, /fetch, /publish <url>, /terms, /addterm, /removeterm, /settings — and
articles in the review commands (/pending, /approve, /reject, /retry, /post, /failed, the card's
buttons). FakeTelegram, FakeAIProvider and a fake web: no network, no real AI."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import sqlalchemy as sa

from tests.conftest import OWNER, STRANGER, Harness, make_harness
from tests.fakes import rss
from tests.integration.test_sources import (
    FA_1,
    FA_2,
    FA_3,
    FEED,
    LISTING,
    SITE_ROBOTS,
    add_source,
    item,
    later,
    page,
)
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Source

PAGE = "https://site.example/news/x1"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def ha(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """A harness with the Persian destination, the fake AI and an empty public web."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    yield h
    await h.rt.close()


def said(replies: list[str], *parts: str) -> bool:
    """One reply that contains every part."""
    return any(all(part in reply for part in parts) for reply in replies)


async def sources(h: Harness) -> list[Source]:
    async with h.rt.db.tx() as repos:
        return await repos.sources.all()


async def article_by_url(h: Harness, url: str) -> Article:
    for article in await h.articles():
        if article.url == url:
            return article
    raise AssertionError(f"no article for {url}")


def short(article: Article) -> str:
    return article.id.hex[:8]


# ------------------------------------------------------------------ /addsource and /sources


async def test_addsource_registers_a_feed_and_its_first_read_is_a_baseline(ha: Harness) -> None:
    h = ha
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    replies = await h.command(OWNER, f"/addsource {FEED} Rap News")
    assert said(replies, "✅ منبع", "Rap News", "اضافه شد"), replies
    assert said(replies, "اولین خواندن", "منتشر نمی‌کند")
    (source,) = await sources(h)
    assert (source.name, source.kind, source.scene, source.url) == ("Rap News", "rss", "fa", FEED)
    assert source.added_by == OWNER and source.active and not source.terms_ok
    defaults = h.rt.cfg.pipeline.sources.defaults
    assert source.reliability == defaults.reliability.value
    assert source.fetch_interval_minutes == defaults.fetch_interval_minutes

    await h.collect()  # D-16: what the feed lists now is only marked as seen
    assert [a.status for a in await h.articles()] == ["ignored_old"]
    h.web.add(FEED, rss(item(h, 2, *FA_2), item(h, 1, *FA_1)))
    later(h, defaults.fetch_interval_minutes + 1)
    await h.collect()
    assert [a.status for a in await h.articles() if a.status != "ignored_old"] == ["published"]
    assert len(h.destination()) == 1

    listing = await h.command(OWNER, "/sources")
    assert said(listing, "🌐 منابع عمومی", f"✅ {source.id} Rap News — RSS/Atom", "news.example")
    assert said(listing, "/sourceschannels")  # the Telegram source channels have their own list
    shown = await h.command(OWNER, f"/source {source.id}")
    assert said(shown, f"لینک: {FEED}", "scene (زبان و کانال مقصد): فارسی (fa)")


async def test_addsource_refuses_internal_and_malformed_links(ha: Harness) -> None:
    h = ha
    cases = {
        "http://127.0.0.1/feed": "عمومی نیست",
        "http://localhost/rss": "عمومی نیست",
        "http://169.254.169.254/latest/meta-data": "عمومی نیست",
        "http://[::1]/feed": "عمومی نیست",
        "http://10.1.2.3/rss": "عمومی نیست",
        "http://router/feed": "عمومی نیست",
        "https://intranet.internal/rss": "عمومی نیست",
        "https://user:secret@news.example/feed": "رمز",
        "ftp://news.example/feed": "http یا https",
        "https://news.example:22/feed": "درگاه",
        "not-a-link": "http یا https",
        f"https://news.example/{'a' * 2100}": "خیلی بلند",
    }
    for url, why in cases.items():
        replies = await h.command(OWNER, f"/addsource {url}")
        assert said(replies, "❌", why), (url, replies)
    assert await sources(h) == []
    assert h.web.requests == []  # refused before any request (the SSRF guard checks again)
    usage = await h.command(OWNER, "/addsource")
    assert said(usage, "/addsource https://")


async def test_a_stranger_cannot_use_the_source_commands(ha: Harness) -> None:
    h = ha
    replies = await h.command(STRANGER, f"/addsource {FEED}")
    assert replies == ["دسترسی ندارید."]
    for text in ("/sources", "/publish https://site.example/a", "/settings ai off", "/fetch 1"):
        replies = await h.command(STRANGER, text)
        assert replies == [], (text, replies)  # the answer's cooldown: no reply flood
    assert await sources(h) == [] and await h.articles() == []
    assert await h.rt.ai.usable() is None


async def test_a_known_link_is_not_added_twice_and_a_removed_source_comes_back(
    ha: Harness,
) -> None:
    h = ha
    await h.command(OWNER, f"/addsource {FEED}")
    (source,) = await sources(h)
    assert source.name == "news.example"  # no name given: the site's
    again = await h.command(OWNER, f"/addsource {FEED}?utm_source=telegram#top")
    assert said(again, "از قبل هست", f"/source {source.id}")

    removed = await h.command(OWNER, f"/removesource {source.id}")
    assert said(removed, "غیرفعال شد")
    assert not (await sources(h))[0].active
    assert said(await h.command(OWNER, "/sources"), "⛔️", "news.example")
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    await h.collect()
    assert h.web.requests == []  # an inactive source is never read

    back = await h.command(OWNER, f"/addsource {FEED} ")
    assert said(back, "دوباره فعال شد")
    assert len(await sources(h)) == 1 and (await sources(h))[0].active
    assert said(await h.command(OWNER, f"/removesource {source.id + 100}"), "منبعی با شمارهٔ")
    assert said(await h.command(OWNER, "/removesource abc"), "شمارهٔ منبع")


# ------------------------------------------------------------------ /source <id> key value


async def test_source_settings_are_validated(ha: Harness) -> None:
    h = ha
    await h.command(OWNER, f"/addsource {FEED}")
    (source,) = await sources(h)
    sid = source.id
    changes = {
        "reliability high": "reliability (اعتبار): بالا",
        "priority 80": "priority (اولویت): ۸۰",
        "scope mixed": "فیلتر ارتباط",
        "mode summarize": "mode (حالت): خلاصه",
        "review on": "review (بازبینی دستی): روشن",
        "interval 60": "interval (فاصلهٔ خواندن): ۶۰ دقیقه",
        "language en": "language (زبان متن منبع): en",
        "name Rap News Two": "Rap News Two",
    }
    for change, shown in changes.items():
        replies = await h.command(OWNER, f"/source {sid} {change}")
        assert said(replies, shown), (change, replies)
    (source,) = await sources(h)
    assert (source.reliability, source.priority, source.scope) == ("high", 80, "mixed")
    assert (source.mode, source.require_review, source.fetch_interval_minutes) == (
        "summarize",
        True,
        60,
    )
    assert (source.language, source.name, source.updated_by) == ("en", "Rap News Two", OWNER)

    assert said(await h.command(OWNER, f"/source {sid} mode default"), "پیش‌فرض مقصد")
    assert said(await h.command(OWNER, f"/source {sid} language auto"), "خودکار")
    (source,) = await sources(h)
    assert source.mode is None and source.language is None

    minimum = h.rt.cfg.pipeline.sources.min_interval_minutes
    errors = {
        f"interval {minimum - 1}": f"عددی بین {minimum} و 1440",
        "priority 101": "عددی بین 0 و 100",
        "reliability great": "مقدارهای مجاز",
        "scope everything": "مقدارهای مجاز",
        "scene xx": "زبان‌های مجاز",
        "language english": "کد دوحرفی",
        "pattern /news/": "فقط برای منبع وب",
        "terms on": "فقط برای منبع وب",
        "active maybe": "on یا off",
        "color red": "کلیدهای مجاز",
    }
    for change, why in errors.items():
        replies = await h.command(OWNER, f"/source {sid} {change}")
        assert said(replies, why), (change, replies)
    assert said(await h.command(OWNER, f"/source {sid} priority"), "مقدار را هم بنویسید")
    assert said(await h.command(OWNER, "/source"), "شمارهٔ منبع")
    (after,) = await sources(h)
    assert (after.priority, after.scope, after.active) == (80, "mixed", True)


async def test_a_web_source_needs_the_terms_and_a_channel_for_its_language(ha: Harness) -> None:
    h = ha
    replies = await h.command(OWNER, f"/addsource {LISTING} web ru Сайт о рэпе")
    assert said(replies, "کانال مقصدی برای زبان روسی (ru)", "/setdestination @channel ru")
    assert said(replies, "terms on", "robots.txt")
    (source,) = await sources(h)
    assert (source.kind, source.scene, source.name) == ("web", "ru", "Сайт о рэпе")
    assert not source.terms_ok

    refused = await h.command(OWNER, f"/fetch {source.id}")
    assert said(refused, "شرایط سایت", f"/source {source.id} terms on")
    replies = await h.command(OWNER, f"/source {source.id} terms on")
    assert said(replies, "terms (شرایط سایت تأیید شده): روشن")
    replies = await h.command(OWNER, f"/source {source.id} pattern /news/#")
    assert said(replies, "pattern (الگوی لینک خبرها): /news/#")
    assert said(await h.command(OWNER, f"/source {source.id} pattern ***"), "نه فقط *")
    assert said(await h.command(OWNER, f"/source {source.id} pattern /news/#5"), "بعد از #")
    no_channel = await h.command(OWNER, f"/fetch {source.id}")
    assert said(no_channel, "کانال مقصدی برای زبان روسی")
    h.web.add(LISTING, "<html><body></body></html>")
    await h.collect()
    assert h.web.requests == []  # D-26: no Russian channel, so the Russian source waits

    moved = await h.command(OWNER, f"/source {source.id} scene fa")
    assert said(moved, "scene (زبان و کانال مقصد): فارسی (fa)")
    await h.collect()
    assert h.web.hits(LISTING) == 1
    (source,) = await sources(h)
    assert (source.link_pattern, source.terms_ok, source.scene) == ("/news/#", True, "fa")


async def test_fetch_makes_a_source_due_now(ha: Harness) -> None:
    h = ha
    h.web.add(FEED, rss())
    await h.command(OWNER, f"/addsource {FEED}")
    (source,) = await sources(h)
    await h.collect()  # the baseline; the next read is due after the interval
    h.web.add(FEED, rss(item(h, 5, *FA_3)))
    later(h, 2)
    await h.collect()
    assert await h.articles() == []  # not due yet
    replies = await h.command(OWNER, f"/fetch {source.id}")
    assert said(replies, "🔄", "در نوبت خواندن")
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "published", article.status_reason
    assert said(await h.command(OWNER, "/fetch 999999"), "منبعی با شمارهٔ")


# ------------------------------------------------------------------ /settings


async def test_settings_switch_the_sources_and_the_ai(ha: Harness, fake: FakeAIProvider) -> None:
    h = ha
    shown = await h.command(OWNER, "/settings")
    assert said(shown, "ai (هوش مصنوعی): روشن", "fake", "مصرف امروز: ۰ از ۱۵۰")
    assert said(shown, "sources (خواندن سایت‌ها و RSS): روشن", "۰ منبع فعال")

    off = await h.command(OWNER, "/settings sources off")
    assert said(off, "sources (خواندن سایت‌ها و RSS): خاموش")
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    await add_source(h)
    result = await h.collect()
    assert result["sources"] == {"off": 1} and h.web.requests == []
    assert said(await h.command(OWNER, "/status"), "منابع عمومی (سایت و RSS): ۱ فعال", "خاموش")
    assert said(await h.command(OWNER, "/sources"), "خواندن منابع خاموش است")
    assert said(await h.command(OWNER, "/settings sources on"), "RSS): روشن")
    await h.collect()
    assert h.web.hits(FEED) == 1

    assert said(await h.command(OWNER, "/settings ai off"), "ai (هوش مصنوعی): خاموش")
    assert await h.rt.ai.usable() == "off"
    calls = len(fake.calls)
    h.web.add(FEED, rss(item(h, 2, *FA_2), item(h, 1, *FA_1)))
    later(h, 31)
    await h.collect()
    assert len(fake.calls) == calls  # no AI call while it is switched off
    assert said(await h.command(OWNER, "/settings ai on"), "ai (هوش مصنوعی): روشن")
    assert await h.rt.ai.usable() is None

    assert said(await h.command(OWNER, "/settings colour on"), "کلیدهای مجاز")
    assert said(await h.command(OWNER, "/settings ai maybe"), "on یا off")
    assert said(await h.command(OWNER, "/settings ai"), "on یا off؟")
    assert said(await h.command(OWNER, "/settings ai on now"), "/settings ai off")


# ------------------------------------------------------------------ terminology


async def test_the_admins_terms(ha: Harness) -> None:
    h = ha
    listed = await h.command(OWNER, "/terms")
    assert said(listed, "📚 فرهنگ اصطلاحات", "• Diss Track ← دیس‌ترک")
    added = await h.command(OWNER, "/addterm Hook Line = هوک‌لاین | بخش تکرارشونده")
    assert said(added, "✅ اصطلاح ذخیره شد: Hook Line ← هوک‌لاین")
    changed = await h.command(OWNER, "/addterm Diss Track = دیس ترک")
    assert said(changed, "Diss Track ← دیس ترک")
    listed = await h.command(OWNER, "/terms")
    assert said(listed, "✍️ Hook Line ← هوک‌لاین — بخش تکرارشونده", "✍️ Diss Track ← دیس ترک")
    assert said(await h.command(OWNER, "/removeterm Hook Line"), "دیگر به کار نمی‌رود")
    assert said(await h.command(OWNER, "/removeterm Diss Track"), "دیگر به کار نمی‌رود")
    listed = await h.command(OWNER, "/terms")
    assert not said(listed, "Hook Line") and not said(listed, "Diss Track ←")
    assert said(await h.command(OWNER, "/removeterm Nothing Here"), "در فرهنگ نیست")
    assert said(await h.command(OWNER, "/removeterm"), "اصطلاح را بنویسید")
    assert said(await h.command(OWNER, "/addterm no equals sign"), "❌")
    glossary = await h.rt.terms.glossary_for("a Diss Track and a Hook Line", "fa")
    assert "Diss Track" not in glossary and "Hook Line" not in glossary


async def test_a_long_list_is_sent_in_parts(ha: Harness) -> None:
    h = ha
    for n in range(60):
        await h.command(
            OWNER, f"/addterm Long Term Number {n:02d} = اصطلاح بلند شمارهٔ {n} | {'ت' * 40}"
        )
    before = len(h.tg.sent(OWNER))
    await h.command(OWNER, "/terms")
    parts = h.tg.sent(OWNER)[before:]
    assert len(parts) >= 2  # Telegram refuses a message over 4096 characters
    assert all(len(p["text"]) <= 4096 for p in parts)
    text = "\n".join(p["text"] for p in parts)
    assert all(f"Long Term Number {n:02d}" in text for n in range(60))


# ------------------------------------------------------------------ /publish <url>


async def test_publish_reads_the_page_and_publishes_it(ha: Harness) -> None:
    h = ha
    h.web.add(PAGE, page(*FA_1))
    replies = await h.command(OWNER, f"/publish {PAGE}")
    assert said(replies, "🔗 در صف خواندن", "فارسی (fa)")
    (article,) = await h.articles()
    assert (article.origin, article.status, article.added_by) == ("manual", "received", OWNER)
    assert h.web.requests == []  # the app reads no page: the collector does

    await h.collect()
    (article,) = await h.articles()
    assert article.status == "published", article.status_reason
    assert (article.title, article.site_name, article.language) == (FA_1[0], "Site Example", "fa")
    assert h.web.hits(SITE_ROBOTS) == 1  # robots.txt first
    (sent,) = h.destination()
    assert "📰 منبع: Site Example" in sent["html"] and PAGE in sent["html"]
    report = await h.command(OWNER, f"/post {short(article)}")
    assert said(report, "📰 خبر", "منتشرشده", "/publish ادمین", "manual_page_read")

    again = await h.command(OWNER, f"/publish {PAGE}?utm_source=telegram")
    assert said(again, "قبلاً ثبت شده", short(article))
    await h.collect()
    assert len(h.destination()) == 1  # golden rule 6


async def test_publish_follows_robots_and_reports_a_broken_link(ha: Harness) -> None:
    h = ha
    h.web.add(SITE_ROBOTS, "User-agent: *\nDisallow: /private/\n", content_type="text/plain")
    private = "https://site.example/private/p1"
    h.web.add(private, page(*FA_2))
    await h.command(OWNER, f"/publish {private}")
    await h.collect()
    assert h.web.hits(private) == 0
    article = await article_by_url(h, private)
    assert (article.status, article.status_reason) == ("rejected", "manual: robots")
    assert any("robots.txt" in m.get("text", "") for m in h.tg.sent(OWNER))

    missing = "https://site.example/news/missing"
    await h.command(OWNER, f"/publish {missing}")
    await h.collect()
    article = await article_by_url(h, missing)
    assert (article.status, article.status_reason) == ("rejected", "manual: http_status")
    assert any("HTTP 404" in m.get("text", "") for m in h.tg.sent(OWNER))
    assert h.destination() == []

    h.web.add(missing, page(*FA_3))  # the site fixed its page: /publish reads it again
    replies = await h.command(OWNER, f"/publish {missing}")
    assert said(replies, "🔗 در صف خواندن")
    await h.collect()
    article = await article_by_url(h, missing)
    assert article.status == "published", article.status_reason
    assert len(h.destination()) == 1


async def test_publish_needs_a_channel_for_its_language(ha: Harness) -> None:
    h = ha
    replies = await h.command(OWNER, f"/publish {PAGE} ru")
    assert said(replies, "کانال مقصدی برای زبان روسی", "این خبر منتشر نمی‌شود")
    assert said(await h.command(OWNER, f"/publish {PAGE} xx"), "زبان‌های مجاز")
    assert said(await h.command(OWNER, "/publish http://127.0.0.1/x"), "عمومی نیست")
    assert said(await h.command(OWNER, "/publish"), "لینک خبر را بنویسید")
    assert said(await h.command(OWNER, f"/publish {PAGE} fa extra"), "لینک خبر را بنویسید")
    assert await h.articles() == []


async def test_publish_of_a_duplicate_page_tells_the_admins(ha: Harness) -> None:
    h = ha
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 7, *FA_1)))
    later(h, 31)
    await h.collect()
    (first,) = await h.articles()
    assert first.status == "published"
    # the same story on another site: the same headline and text
    h.web.add(PAGE, page(*FA_1))
    await h.command(OWNER, f"/publish {PAGE}")
    await h.collect()
    copy = await article_by_url(h, PAGE)
    assert copy.status == "ignored_duplicate" and copy.duplicate_of == first.id
    assert any(
        "تکراری است" in m.get("text", "") and f"/approve {short(copy)}" in m.get("text", "")
        for m in h.tg.sent(OWNER)
    )
    assert len(h.destination()) == 1


async def test_publish_of_a_link_the_bot_left_out(ha: Harness, fake: FakeAIProvider) -> None:
    """An item the relevance filter left out is processed again as the admin's own."""
    h = ha
    h.web.add(FEED, rss())
    await add_source(h, scope="mixed", language="en")
    await h.collect()
    story = item(h, 8, "Football club wins the cup", "The match ended two to one.")
    h.web.add(FEED, rss(story))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "ignored_irrelevant"
    replies = await h.command(OWNER, f"/publish {article.url}")
    assert said(replies, "🔗 در صف خواندن", short(article))
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "published", article.status_reason
    assert (article.meta or {}).get("manual") == OWNER
    assert (article.relevance or {}).get("verdict") == "relevant"  # the admin chose it


# ------------------------------------------------------------------ articles in the review commands


async def _sensitive_articles(h: Harness, count: int) -> list[Article]:
    h.web.add(FEED, rss())
    await add_source(h, language="en")
    await h.collect()
    stories = [
        item(h, 20 + n, f"Rapper arrested after concert {n}", f"Police detained rapper {n}.")
        for n in range(count)
    ]
    h.web.add(FEED, rss(*stories))
    later(h, 31)
    await h.collect()
    found = [a for a in await h.articles() if a.status == "pending_review"]
    assert len(found) == count
    return sorted(found, key=lambda a: a.url)


async def test_articles_in_the_review_commands(ha: Harness) -> None:
    h = ha
    first, second, third = await _sensitive_articles(h, 3)
    pending = await h.command(OWNER, "/pending")
    assert said(pending, "📰 خبرهای سایت‌ها منتظر تأیید: 3", short(first), short(second))
    report = await h.command(OWNER, f"/post {short(first)}")
    assert said(report, f"📰 خبر {short(first)}", "منتظر تأیید", "دلیل بازبینی")

    # the card's ✅ button
    cards = [
        m
        for m in h.tg.sent(OWNER)
        if m.get("text", "").startswith("🕵️ خبر منتظر تأیید") and short(first) in m["text"]
    ]
    assert len(cards) == 1
    replies = await h.click(OWNER, f"ar:a:{first.id.hex}", cards[0])
    assert said(replies, "✅ خبر", "تأیید شد")
    assert h.tg.messages[OWNER][cards[0]["message_id"]]["reply_markup"] == {"inline_keyboard": []}
    await h.run()
    assert len(h.destination()) == 1

    assert said(await h.command(OWNER, f"/reject {short(second)}"), "❌ خبر", "رد شد")
    assert said(await h.command(OWNER, f"/approve {short(second)}"), "منتظر تأیید نیست")
    assert said(await h.command(OWNER, f"/approve {third.id.hex}"), "تأیید شد")
    await h.run()
    assert len(h.destination()) == 2
    assert said(await h.command(OWNER, f"/retry {short(third)}"), "فقط خبر ناموفق")
    assert said(await h.command(OWNER, "/approve zz"), "شناسه معتبر نیست")
    assert said(await h.command(OWNER, "/approve abcdef12"), "پیدا نشد")
    assert said(await h.command(OWNER, "/approve"), "/approve 1a2b3c4d")
    stale = await h.click(OWNER, "ar:r:not-a-hex-id", cards[0])
    assert said(stale, "دیگر معتبر نیست")
    pending = await h.command(OWNER, "/pending")
    assert said(pending, "هیچ پستی منتظر تأیید نیست") and not said(pending, "📰")


async def test_failed_articles_are_listed_and_retried(ha: Harness) -> None:
    h = ha
    (article,) = await _sensitive_articles(h, 1)
    async with h.rt.db.tx() as repos:
        row = await repos.articles.get_for_update(article.id)
        assert row is not None
        row.status = "failed"
        row.processed_at = None  # failed before a decision (an AI outage)
        row.status_reason = "ai: unavailable"
    failed = await h.command(OWNER, "/failed")
    assert said(failed, "خبر ناموفق", f"/retry {short(article)}")
    retried = await h.command(OWNER, f"/retry {short(article)}")
    assert said(retried, "🔁 خبر", "دوباره پردازش می‌شود")
    await h.collect()
    async with h.rt.db.tx() as repos:
        again = await repos.articles.get(article.id)
    assert again is not None and again.status == "pending_review"  # still sensitive


async def test_status_and_stats_count_public_sources(ha: Harness) -> None:
    h = ha
    h.web.add(FEED, rss())
    await h.command(OWNER, f"/addsource {FEED} Rap News")
    await h.collect()
    h.web.add(FEED, rss(item(h, 30, *FA_2)))
    later(h, 31)
    await h.collect()
    status = await h.command(OWNER, "/status")
    assert said(status, "منابع عمومی (سایت و RSS): ۱ فعال", "fake · امروز")
    stats = await h.command(OWNER, "/stats")
    assert said(stats, "خبرهای سایت‌ها و RSS", "• Rap News:", "منتشر ۱")
    async with h.rt.db.tx() as repos:
        count = await repos.session.scalar(sa.select(sa.func.count()).select_from(Article))
    assert count == 1


async def test_status_says_why_there_is_no_ai(db: Database, cfg: AppConfig) -> None:
    h = make_harness(db, cfg)  # no key: no AI
    await h.rt.start()
    status = await h.command(OWNER, "/status")
    assert said(status, "هوش مصنوعی: ندارد (WANGER_RAPNEWS_GEMINI_API_KEY is not set)")
    shown = await h.command(OWNER, "/settings")
    assert said(shown, "ارائه‌دهنده: ندارد", "بازنویسی و خلاصه اجرا نمی‌شوند")
    await h.rt.close()


async def test_status_shows_the_ai_switch(ha: Harness) -> None:
    h = ha
    assert said(await h.command(OWNER, "/status"), "هوش مصنوعی: fake · امروز ۰ از ۱۵۰")
    await h.command(OWNER, "/settings ai off")
    assert said(await h.command(OWNER, "/status"), "هوش مصنوعی: fake · ⏸ خاموش")


async def test_help_lists_the_phase_2_commands(ha: Harness) -> None:
    replies = await ha.command(OWNER, "/help")
    for command in (
        "/addsource",
        "/sources",
        "/source ",
        "/fetch",
        "/publish",
        "/terms",
        "/settings",
    ):
        assert said(replies, command), command
