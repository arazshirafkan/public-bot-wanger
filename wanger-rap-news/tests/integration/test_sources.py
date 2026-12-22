"""Phase 2 end to end: public sources → collector → article pipeline → destination, with a fake
web (httpx MockTransport, a fixed DNS table), FakeAIProvider and FakeTelegram — no network, no
real AI. Every test runs on SQLite and, when configured, on PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from email.utils import format_datetime
from typing import Any

import pytest
import sqlalchemy as sa

from tests.conftest import ADMIN2, DEST_ID, OWNER, Harness, make_harness
from tests.fakes import rss
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.provider import (
    AIBudgetExhausted,
    AIFailed,
    ClassifyOutput,
    SensitiveOutput,
    SummaryOutput,
)
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import Category, Verification
from wanger_rapnews.sources.articles import canonical, policy_of
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import AIRun, PublishedPost, Source, SourceHealth, Summary

FEED = "https://news.example/feed.xml"
FEED2 = "https://other.example/rss"
ROBOTS = "https://news.example/robots.txt"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def hs(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """A harness with a destination, the fake AI and an empty public web."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    yield h
    await h.rt.close()


async def add_source(h: Harness, url: str = FEED, **values: Any) -> int:
    defaults = h.rt.cfg.pipeline.sources.defaults
    found = canonical(url, policy_of(h.rt.cfg.pipeline.sources.url_policy))
    assert found is not None
    now = h.clock.now()
    row = {
        "name": "News Example",
        "kind": "rss",
        "url": url,
        "url_key": found[1],
        "site_url": None,
        "language": None,
        "reliability": defaults.reliability.value,
        "priority": defaults.priority,
        "scope": "dedicated",
        "mode": "smart",
        "require_review": False,
        "active": True,
        "terms_ok": False,
        "link_pattern": None,
        "fetch_interval_minutes": 30,
        "consecutive_failures": 0,
        "created_at": now,
        "updated_at": now,
        **values,
    }
    async with h.rt.db.tx() as repos:
        source = await repos.sources.add(row)
    assert source is not None
    return source.id


def item(
    h: Harness, n: int, title: str, description: str, *, hours_ago: float = 1
) -> dict[str, str]:
    when = h.clock.now() - timedelta(hours=hours_ago)
    return {
        "title": title,
        "link": f"https://news.example/news/{n}?utm_source=rss",
        "description": description,
        "guid": f"news-{n}",
        "pubDate": format_datetime(when),
    }


FA_1 = (
    "آلبوم تازهٔ یک رپر ایرانی منتشر شد",
    "این آلبوم ده قطعه دارد و با همکاری دو تهیه‌کننده ساخته شده است.",
)
FA_2 = (
    "کنسرت رپ فارسی در تهران برگزار می‌شود",
    "این کنسرت ماه آینده با حضور چند رپر برگزار خواهد شد.",
)
FA_3 = (
    "ترک جدید رپ فارسی با موزیک ویدیو منتشر شد",
    "این ترک در کانال رسمی هنرمند منتشر شده و ویدیوی آن هم آماده است.",
)


async def health(h: Harness, source_id: int) -> list[SourceHealth]:
    async with h.rt.db.tx() as repos:
        return list(reversed(await repos.sources.recent_health(source_id, 20)))


async def source_row(h: Harness, source_id: int) -> Source:
    async with h.rt.db.tx() as repos:
        source = await repos.sources.get(source_id)
    assert source is not None
    return source


def later(h: Harness, minutes: float) -> None:
    h.clock.advance(minutes * 60)


# ------------------------------------------------------------------ the main path


async def test_first_fetch_is_a_baseline_then_new_items_are_published_once(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss(item(h, 1, *FA_1), item(h, 2, *FA_2)), content_type="application/rss+xml")
    source_id = await add_source(h)

    result = await h.collect()
    assert result["sources"] == {"ok": 1, "new": 0}
    articles = await h.articles()
    assert [a.status for a in articles] == ["ignored_old", "ignored_old"]  # D-16: nothing floods
    assert h.destination() == []
    assert (await health(h, source_id))[-1].status == "ok"

    # a new entry appears; the next fetch is due after the interval
    h.web.add(
        FEED,
        rss(item(h, 3, *FA_3), item(h, 1, *FA_1), item(h, 2, *FA_2)),
        content_type="application/rss+xml",
    )
    await h.collect()
    assert h.destination() == []  # not due yet
    later(h, 31)
    result = await h.collect()
    assert result["sources"] == {"ok": 1, "new": 1}
    new = [a for a in await h.articles() if a.status != "ignored_old"]
    assert len(new) == 1 and new[0].status == "published"
    article = new[0]
    assert article.url == "https://news.example/news/3"  # tracking parameters removed
    assert article.mode_used == "summarize"  # an article is always a short summary (D-18)

    sent = h.destination()
    assert len(sent) == 1
    text = sent[0]["html"]
    assert text.startswith("🎤 <b>")
    assert "📝 از متن منبع:" in text and f"<blockquote>{FA_3[1]}</blockquote>" in text
    assert f"📌 وضعیت: {Verification.UNVERIFIED.label_fa}" in text
    assert "📰 منبع: News Example" in text
    assert '<a href="https://news.example/news/3">متن کامل در سایت منبع</a>' in text
    assert "@rap_dest" in text
    (payload,) = [p for m, p in h.tg.calls if m == "sendMessage" and p["chat_id"] == DEST_ID]
    assert payload["link_preview_options"] == {"url": "https://news.example/news/3"}

    # the audit trail: the summary with its prompt version, every AI call linked to the article
    async with h.rt.db.tx() as repos:
        summaries = list(await repos.session.scalars(sa.select(Summary)))
        runs = list(await repos.session.scalars(sa.select(AIRun)))
        sends = await repos.published.for_article(article.id)
    assert [s.kind for s in summaries] == ["summarize"] and summaries[0].article_id == article.id
    assert summaries[0].prompt_version.startswith("summarize.v")
    assert {r.operation for r in runs} >= {"summarize", "verify", "classify"}
    assert all(r.article_id == article.id and r.telegram_post_id is None for r in runs)
    assert [s.idempotency_key for s in sends] == [f"article:{article.id}:0"]

    # golden rule 6: the feed keeps listing it; it is never sent again
    for _ in range(3):
        later(h, 31)
        await h.collect()
    assert len(h.destination()) == 1


async def test_conditional_get_and_not_modified(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss(item(h, 1, *FA_1)), headers={"etag": '"v1"'})
    source_id = await add_source(h)
    await h.collect()
    later(h, 31)
    await h.collect()
    statuses = [row.status for row in await health(h, source_id)]
    assert statuses == ["ok", "not_modified"]
    last = h.web.requests[-1]
    assert last[0] == "news.example" and last[2].get("if-none-match") == '"v1"'
    assert last[2]["user-agent"].startswith("WangerRapNewsBot/")


async def test_the_destination_is_never_a_source_of_itself(hs: Harness) -> None:
    """Golden rule 5 for public sources: nothing the bot published comes back in (an article is
    sent once by its idempotency key, and the same URL is one article)."""
    h = hs
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    await add_source(h)
    await h.collect()
    h.web.add(FEED2, rss(item(h, 1, *FA_1)))  # another feed lists the very same article
    await add_source(h, FEED2, name="Other")
    later(h, 31)
    await h.collect()
    assert len(await h.articles()) == 1


# ------------------------------------------------------------------ dedup, age, relevance


async def test_exact_duplicate_on_another_site_is_left_out(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    h.web.add(FEED2, rss())
    first = await add_source(h)
    second = await add_source(h, FEED2, name="Other")
    await h.collect()  # both baselines (empty)
    same = {"title": FA_1[0], "description": FA_1[1]}
    h.web.add(FEED, rss({**item(h, 5, *FA_1), **same}))
    other = {**item(h, 9, *FA_1), **same, "link": "https://other.example/story/9", "guid": "o9"}
    h.web.add(FEED2, rss(other))
    later(h, 31)
    await h.collect()
    by_source = {a.source_id: a for a in await h.articles()}
    statuses = sorted([by_source[first].status, by_source[second].status])
    assert statuses == ["ignored_duplicate", "published"]
    assert len(h.destination()) == 1


async def test_old_items_are_never_published(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 7, *FA_1, hours_ago=72)))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "ignored_old" and article.status_reason == "older than max_age_hours"
    assert h.destination() == []


async def test_mixed_source_relevance_filter(hs: Harness, fake: FakeAIProvider) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h, scope="mixed", language="en")
    await h.collect()
    football = item(h, 1, "Football: the derby ends in a draw", "Both teams scored twice.")
    concert = item(h, 2, "A big concert in Tehran next month", "Tickets go on sale on Monday.")
    fake.outputs["classify"] = lambda text: ClassifyOutput(
        categories=[Category.CONCERT],
        is_rap_news="Tehran" in text and "rap" in text.lower(),
        importance=50,
        confidence=80,
    )
    h.web.add(FEED, rss(football, concert))
    later(h, 31)
    await h.collect()
    by_title = {a.title: a for a in await h.articles()}
    left = by_title[football["title"]]
    assert left.status == "ignored_irrelevant" and left.status_reason == "no_signal"
    assert not any(football["title"] in text for _, text in fake.calls)  # no AI for it
    unsure = by_title[concert["title"]]
    assert unsure.status == "ignored_irrelevant" and unsure.status_reason == "ai_no"
    assert unsure.relevance is not None and unsure.relevance["context"] == ["tehran*"]
    assert h.destination() == []


async def test_relevant_mixed_item_reuses_the_ai_classification(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h, scope="mixed", language="en")
    await h.collect()
    story = item(h, 3, "Persian rapper announces a new album", "The album comes out in May.")
    h.web.add(FEED, rss(story))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "published", article.status_reason
    operations = [name for name, _ in fake.calls]
    assert operations.count("classify") == 1  # the relevance answer gives the scores too
    assert "detect_sensitive_content" in operations  # D-25: not Persian → the AI looks too


# ------------------------------------------------------------------ the review gate


async def test_sensitive_english_item_waits_for_a_human(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h, language="en")
    await h.collect()
    story = item(h, 4, "Rapper arrested after a concert", "Police detained the rapper on Friday.")
    h.web.add(FEED, rss(story))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert any(r.startswith("sensitive:") for r in (article.review or {})["reasons"])
    assert h.destination() == []
    cards = [m for m in h.tg.sent(OWNER) if "خبر منتظر تأیید" in m.get("text", "")]
    assert cards and cards[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == (
        f"ar:a:{article.id.hex}"
    )
    assert any("خبر منتظر تأیید" in m.get("text", "") for m in h.tg.sent(ADMIN2))
    reply = await h.rt.article_review.approve(article.id, OWNER)
    assert "✅" in reply
    await h.run()
    assert len(h.destination()) == 1


async def test_ai_says_sensitive_for_a_foreign_item(hs: Harness, fake: FakeAIProvider) -> None:
    h = hs
    fake.outputs["detect_sensitive_content"] = SensitiveOutput(
        sensitive=True, topics=["health"], reason="a hospital stay"
    )
    h.web.add(FEED, rss())
    await add_source(h, language="en")
    await h.collect()
    h.web.add(FEED, rss(item(h, 6, "Rapper cancels the tour", "He needs some rest, he said.")))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert (article.review or {})["reasons"] == ["sensitive_ai"]
    assert (article.ai_output or {})["sensitive_check"]["topics"] == ["health"]


async def test_without_ai_an_article_waits_and_is_published_as_a_copy(
    db: Database, cfg: AppConfig
) -> None:
    h = make_harness(db, cfg)  # no provider: NoAIProvider
    await h.rt.start()
    await h.setup_channels()
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 8, *FA_1)))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert (article.review or {})["reasons"] == ["ai_unavailable"]
    await h.rt.article_review.approve(article.id, OWNER)
    await h.run()
    (sent,) = h.destination()
    assert sent["html"].startswith(f"🎤 <b>{FA_1[0]}</b>")  # the source's own headline
    assert f"<blockquote>{FA_1[1]}</blockquote>" in sent["html"]
    await h.rt.close()


async def test_copy_mode_of_a_foreign_item_needs_a_human(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h, mode="copy", language="en")
    await h.collect()
    h.web.add(FEED, rss(item(h, 2, "New Persian rap album out today", "Ten tracks, two features.")))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert "foreign_language" in (article.review or {})["reasons"]
    assert article.excerpt is None  # no English quote in a Persian channel by default


async def test_stream_numbers_need_a_human(hs: Harness, fake: FakeAIProvider) -> None:
    """Golden rule 10: a stream count in the summary waits for a human to check its source and
    time, even when the number is the source's own."""
    h = hs
    fake.outputs["summarize"] = SummaryOutput(
        headline="رکورد تازه", summary="این آهنگ در یک هفته ۲ میلیون بار استریم شد."
    )
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    numbers = (
        "آهنگ تازهٔ این رپر در اسپاتیفای رکورد زد",
        "این آهنگ در یک هفته ۲ میلیون بار استریم شد.",
    )
    h.web.add(FEED, rss(item(h, 3, *numbers)))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert "stream_numbers" in (article.review or {})["reasons"]


async def test_postcheck_sends_an_invented_number_to_review(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    fake.outputs["summarize"] = SummaryOutput(
        headline="آلبوم جدید", summary="این آلبوم ۱۲ قطعه دارد و ۳۰۰ هزار بار شنیده شد."
    )
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 3, *FA_1)))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "pending_review"
    assert any(r.startswith("postcheck:") for r in (article.review or {})["reasons"])


async def test_rejecting_an_article(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h, require_review=True)
    await h.collect()
    h.web.add(FEED, rss(item(h, 3, *FA_1)))
    later(h, 31)
    await h.collect()
    (article,) = await h.articles()
    assert (article.review or {})["reasons"] == ["require_review"]
    assert "❌" in await h.rt.article_review.reject(article.id, OWNER)
    await h.run()
    assert h.destination() == []
    (article,) = await h.articles()
    assert article.status == "rejected"


# ------------------------------------------------------------------ AI budget and failures


async def test_an_exhausted_ai_budget_makes_articles_wait(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    fake.errors["summarize"] = AIBudgetExhausted("the daily budget is used up")
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 3, *FA_1)))
    later(h, 31)
    result = await h.collect()
    assert result["articles"] == {"article:deferred": 1}
    (article,) = await h.articles()
    assert article.status == "processing" and h.destination() == []
    del fake.errors["summarize"]
    later(h, 10)
    await h.collect()
    assert (await h.articles())[0].status == "processing"  # waits budget_retry_minutes
    later(h, 25)
    await h.collect()
    assert (await h.articles())[0].status == "published"
    assert len(h.destination()) == 1


async def test_a_failing_ai_is_retried_then_a_dead_letter(
    hs: Harness, fake: FakeAIProvider
) -> None:
    h = hs
    fake.errors["summarize"] = AIFailed("invalid JSON")
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 3, *FA_1)))
    later(h, 31)
    await h.collect()
    retry_minutes = h.rt.cfg.pipeline.articles.ai_retry_minutes
    for _ in range(h.rt.cfg.pipeline.publish.max_attempts):
        later(h, retry_minutes + 1)
        await h.collect()
    (article,) = await h.articles()
    assert article.status == "failed"
    assert any("🛑" in m.get("text", "") for m in h.tg.sent(OWNER))
    del fake.errors["summarize"]
    assert "🔁" in await h.rt.article_review.retry(article.id, OWNER)
    await h.collect()
    assert (await h.articles())[0].status == "published"


async def test_an_uncertain_send_is_never_repeated(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, rss())
    await add_source(h)
    await h.collect()
    h.web.add(FEED, rss(item(h, 3, *FA_1)))
    later(h, 31)
    h.tg.uncertain_next("sendMessage")
    await h.collect()
    (article,) = await h.articles()
    assert article.status == "uncertain"
    later(h, 60)
    await h.collect()
    await h.run(horizon=3600)
    async with h.rt.db.tx() as repos:
        sends = list(await repos.session.scalars(sa.select(PublishedPost)))
    assert [s.status for s in sends] == ["uncertain"]
    assert h.destination() == []


# ------------------------------------------------------------------ robots, errors, SSRF


async def test_robots_txt_disallow_is_respected(hs: Harness) -> None:
    h = hs
    h.web.add(ROBOTS, "User-agent: *\nDisallow: /\n", content_type="text/plain")
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    source_id = await add_source(h)
    await h.collect()
    assert h.web.hits(FEED) == 0 and h.web.hits(ROBOTS) == 1
    assert (await health(h, source_id))[-1].status == "robots"
    source = await source_row(h, source_id)
    assert source.robots_allowed is False and source.robots_reason == "disallowed by robots.txt"
    notices = [m["text"] for m in h.tg.sent(OWNER) if "robots.txt" in m.get("text", "")]
    assert len(notices) == 1
    later(h, 60 * 25)
    await h.collect()
    notices = [m["text"] for m in h.tg.sent(OWNER) if "robots.txt" in m.get("text", "")]
    assert len(notices) == 1  # told once
    assert h.web.hits(FEED) == 0


async def test_our_own_robots_group_is_followed(hs: Harness) -> None:
    h = hs
    h.web.add(
        ROBOTS,
        "User-agent: *\nDisallow: /\n\nUser-agent: WangerRapNewsBot\nAllow: /feed.xml\n",
        content_type="text/plain",
    )
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    source_id = await add_source(h)
    await h.collect()
    assert h.web.hits(FEED) == 1
    assert (await health(h, source_id))[-1].status == "ok"


async def test_a_failing_source_backs_off_and_the_admins_are_told_once(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, "oops", status=500)
    source_id = await add_source(h)
    cfg = h.rt.cfg.pipeline.sources
    for failures in range(1, cfg.notify_after_failures + 2):
        await h.collect()
        source = await source_row(h, source_id)
        assert source.consecutive_failures == failures
        wait = min(cfg.max_backoff_minutes, 30 * 2**failures)
        assert source.next_fetch_at == h.clock.now() + timedelta(minutes=wait)
        later(h, wait + 1)
    notices = [m["text"] for m in h.tg.sent(OWNER) if "پشت سر هم خوانده نشد" in m.get("text", "")]
    assert len(notices) == 1
    h.web.add(FEED, rss(item(h, 1, *FA_1)))
    await h.collect()
    source = await source_row(h, source_id)
    assert source.consecutive_failures == 0 and source.last_success_at is not None
    assert any("دوباره خوانده شد" in m.get("text", "") for m in h.tg.sent(OWNER))
    # the first successful fetch is still the baseline
    assert [a.status for a in await h.articles()] == ["ignored_old"]


async def test_a_source_on_a_private_address_is_never_requested(hs: Harness) -> None:
    h = hs
    h.web.dns["intranet.example"] = ["10.1.2.3"]
    h.web.add("https://intranet.example/feed", rss(item(h, 1, *FA_1)))
    source_id = await add_source(h, "https://intranet.example/feed", name="Intranet")
    await h.collect()
    assert not any(host == "intranet.example" for host, _, _ in h.web.requests)
    source = await source_row(h, source_id)
    assert source.robots_allowed is False and "blocked" in (source.robots_reason or "")
    assert await h.articles() == []


async def test_a_broken_feed_is_a_parse_error(hs: Harness) -> None:
    h = hs
    h.web.add(FEED, "<html><body>not a feed</body></html>")
    source_id = await add_source(h)
    await h.collect()
    assert (await health(h, source_id))[-1].status == "parse_error"


# ------------------------------------------------------------------ web sources


LISTING = "https://site.example/news/"
SITE_ROBOTS = "https://site.example/robots.txt"


def page(title: str, description: str, *, body: str = "", extra: str = "") -> str:
    return (
        '<html lang="fa"><head>'
        f"<title>{title}</title>"
        f'<meta property="og:title" content="{title}">'
        f'<meta name="description" content="{description}">'
        '<meta property="og:type" content="article">'
        '<meta property="og:site_name" content="Site Example">'
        f"{extra}</head><body><article><p>{body or description}</p></article></body></html>"
    )


def listing(*paths: str) -> str:
    links = "".join(f'<li><a href="{p}">story</a></li>' for p in paths)
    return f"<html><body><nav><a href='/'>home</a></nav><ul>{links}</ul></body></html>"


async def add_web_source(h: Harness, **values: Any) -> int:
    settings = {"terms_ok": True, "link_pattern": r"/news/\w+", **values}
    return await add_source(h, LISTING, kind="web", name="Site Example", **settings)


async def test_web_source_needs_the_admins_terms_confirmation(hs: Harness) -> None:
    h = hs
    h.web.add(LISTING, listing("/news/a1"))
    await add_web_source(h, terms_ok=False)
    await h.collect()
    assert h.web.requests == []


async def test_web_source_baseline_then_new_pages(hs: Harness) -> None:
    h = hs
    h.web.add(SITE_ROBOTS, "User-agent: *\nDisallow: /news/private\n", content_type="text/plain")
    h.web.add(LISTING, listing("/news/a1", "/news/a2"))
    h.web.add("https://site.example/news/a1", page(*FA_1))
    h.web.add("https://site.example/news/a2", page(*FA_2))
    source_id = await add_web_source(h)
    await h.collect()
    assert h.web.hits("https://site.example/news/a1") == 0  # D-16: the baseline reads no page
    assert await h.articles() == []

    h.web.add(LISTING, listing("/news/a3", "/news/private1", "/news/a1", "/news/a2"))
    h.web.add("https://site.example/news/a3", page(*FA_3, body="متن کامل خبر که منتشر نمی‌شود."))
    h.web.add("https://site.example/news/private1", page(*FA_2))
    later(h, 31)
    await h.collect()
    assert h.web.hits("https://site.example/news/a3") == 1
    assert h.web.hits("https://site.example/news/private1") == 0  # robots.txt
    (article,) = await h.articles()
    assert article.origin == "web" and article.status == "published", article.status_reason
    assert article.content == "متن کامل خبر که منتشر نمی‌شود."  # AI input only (D-18)
    text = h.destination()[0]["text"]
    assert "متن کامل خبر که منتشر نمی‌شود" not in text
    assert "📰 منبع: Site Example" in text
    source = await source_row(h, source_id)
    assert (source.meta or {}).get("queue") == []


async def test_web_page_snippet_rules_and_paywall(hs: Harness) -> None:
    h = hs
    h.web.add(LISTING, listing())
    await add_web_source(h)
    await h.collect()
    nosnippet = page(*FA_1, extra='<meta name="robots" content="nosnippet">')
    paywalled = page(
        *FA_2,
        extra=(
            '<script type="application/ld+json">{"@type": "NewsArticle", '
            '"isAccessibleForFree": false}</script>'
        ),
    )
    h.web.add("https://site.example/news/b1", nosnippet)
    h.web.add("https://site.example/news/b2", paywalled)
    h.web.add(LISTING, listing("/news/b1", "/news/b2"))
    later(h, 31)
    await h.collect()
    by_title = {a.title: a for a in await h.articles()}
    first, second = by_title[FA_1[0]], by_title[FA_2[0]]
    assert first.excerpt is None and (first.meta or {}).get("snippet_limit") == 0
    assert second.paywalled and second.excerpt is None and second.content == ""
    for sent in h.destination():
        assert "<blockquote>" not in sent["html"]


async def test_a_long_crawl_delay_spreads_pages_over_cycles(hs: Harness) -> None:
    h = hs
    h.web.add(SITE_ROBOTS, "User-agent: *\nCrawl-delay: 60\n", content_type="text/plain")
    h.web.add(LISTING, listing())
    source_id = await add_web_source(h)
    await h.collect()
    h.web.add(LISTING, listing("/news/c1", "/news/c2"))
    h.web.add("https://site.example/news/c1", page(*FA_1))
    h.web.add("https://site.example/news/c2", page(*FA_2))
    later(h, 31)
    await h.collect()  # the listing only: the next request must wait 60 s
    assert h.web.hits("https://site.example/news/c1") == 0
    source = await source_row(h, source_id)
    assert source.meta is not None and len(source.meta["queue"]) == 2
    later(h, 0.5)
    await h.collect()
    assert h.web.hits("https://site.example/news/c1") == 0  # not before the pause
    later(h, 1)
    await h.collect()
    assert h.web.hits("https://site.example/news/c1") == 1
    assert h.web.hits("https://site.example/news/c2") == 0
    later(h, 1.1)
    await h.collect()
    assert h.web.hits("https://site.example/news/c2") == 1
    assert len(h.destination()) == 2
