"""Integration: fixture RSS → articles → classify → screen → dedup → Telegram (fake). In-memory SQLite;
tests/test_postgres.py runs the same flows on a real PostgreSQL."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa

from wanger_trade.adapters.telegram.client import TelegramRateLimited
from wanger_trade.db.tables import Article, ProcessingJob, PublishedPost, SourceHealth, SystemLog
from wanger_trade.domain.enums import PublishMode, RunStatus, Stage

from .conftest import (
    BANK_URL,
    CPI_FA,
    CPI_OTHER,
    HACK,
    MULTI_URL,
    NOW,
    OPEC,
    PUBLISHABLE,
    RETAIL,
    WIRE_URL,
    Harness,
    default_sources,
    feed,
    later_multi_items,
    make_config,
    not_sent,
    rss,
    source,
    uncertain,
)


async def statuses(h: Harness) -> dict[str, str]:
    async with h.repos() as repos:
        rows = (
            await repos.session.execute(sa.select(Article.title_original, Article.status))
        ).all()
    return {title: status for title, status in rows}


async def articles(h: Harness) -> dict[str, Article]:
    async with h.repos() as repos:
        rows = (await repos.session.scalars(sa.select(Article))).all()
    return {a.title_original: a for a in rows}


async def first_run(h: Harness) -> None:
    summary = await h.run()
    assert summary.status is RunStatus.OK, summary.as_dict()


async def second_run_with_news(h: Harness) -> None:
    h.server.add(MULTI_URL, rss(later_multi_items()))
    h.clock.advance(minutes=15)
    await h.run()


# ------------------------------------------------------------------ first run / flood


async def test_first_run_stores_everything_and_publishes_nothing(harness: Harness) -> None:
    await first_run(harness)
    assert harness.telegram.sent() == []
    found = await statuses(harness)
    assert set(found.values()) == {"baseline"}, found  # the old item too: baseline wins
    assert len(found) == 6
    # every stored item has its market, even when it is never published
    by_title = await articles(harness)
    assert by_title["Eurozone inflation eases to 2.1% in November"].market == "macro"
    etf = by_title["Bitcoin ETFs take in $1.2 billion in a week"]
    assert (etf.market, etf.assets, etf.event_type) == ("crypto", ["BTC"], "etf_flow")
    decision = by_title["Example Bank keeps rates unchanged at 3.75%"]
    assert decision.event_type == "rate_decision"


async def test_only_news_that_arrives_later_is_published(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    found = await statuses(harness)
    assert found[OPEC] == "published"
    assert found[CPI_OTHER] == "published"  # another number: another piece of news
    assert found[RETAIL] == "published"
    assert found[CPI_FA] == "published"
    assert found["Too old: oil inventories of last week"] == "stale"
    assert found["Baseline: gold prices already in the feed"] == "baseline"
    sent = [p["text"] for p in harness.telegram.sent()]
    assert len(sent) == PUBLISHABLE
    opec = next(t for t in sent if "OPEC" in t)
    assert opec == (
        "🛢 <b>OPEC+ agrees to raise oil output by 411,000 barrels a day</b>\n\n"
        "🏷 دارایی: BRENT\n"
        "🕒 زمان: ۱۴:۳۰ تهران\n"
        "📌 وضعیت: گزارش اولیه\n"
        '🔗 منبع: <a href="https://multi.example/n/4">Example Markets</a>\n'
        "#نفت_برنت #نفت_و_کالا\n\n"
        "ℹ️ فقط خبر است، نه توصیهٔ مالی."
    )
    payload = harness.telegram.sent()[0]
    assert payload["chat_id"] == -1001234567890 and payload["parse_mode"] == "HTML"
    assert all(t.endswith("ℹ️ فقط خبر است، نه توصیهٔ مالی.") for t in sent)


async def test_sensitive_news_waits_and_non_news_is_rejected(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    rows = await articles(harness)
    assert rows[HACK].status == "pending_review"
    assert "event:hack_exploit" in (rows[HACK].review_reason or "")
    reasons = {t: r.status_reason for t, r in rows.items() if r.status == "rejected"}
    assert reasons == {
        "Claim the new token airdrop on Solana today": "promo:airdrop",
        "Bitcoin technical analysis: 100-hour moving average in focus": (
            "technical:technical analysis"
        ),
        "Star singer announces a world tour for next summer": "not_market_news",
    }
    for _ in range(3):  # a held item never slips out later
        harness.clock.advance(minutes=15)
        await harness.run()
    text = " ".join(p["text"] for p in harness.telegram.sent())
    assert "hacked" not in text and "airdrop" not in text and "singer" not in text


async def test_duplicates_are_found_and_never_posted(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    async with harness.repos() as repos:
        dups = (
            await repos.session.scalars(sa.select(Article).where(Article.status == "duplicate"))
        ).all()
    reasons = sorted(a.status_reason or "" for a in dups)
    assert len(dups) == 2, reasons
    assert any(r.startswith("exact/url") for r in reasons)  # same URL, tracking params differ
    assert any(r.startswith("near/title") for r in reasons)
    sent = " ".join(p["text"] for p in harness.telegram.sent())
    assert "2.1%" not in sent


async def test_two_runs_in_a_row_never_repeat_a_post(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    before = len(harness.telegram.sent())
    harness.clock.advance(minutes=15)
    summary = await harness.run()
    assert summary.status is RunStatus.OK
    assert len(harness.telegram.sent()) == before
    async with harness.repos() as repos:
        posts = (await repos.session.scalars(sa.select(PublishedPost))).all()
    assert len(posts) == before and {p.status for p in posts} == {"sent"}
    assert len({(p.article_id, p.channel_id) for p in posts}) == len(posts)


async def test_max_posts_per_run(harness: Harness) -> None:
    harness.config = make_config(max_posts_per_run=2)
    await first_run(harness)
    await second_run_with_news(harness)
    assert len(harness.telegram.sent()) == 2
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len(harness.telegram.sent()) == PUBLISHABLE  # the rest waits for the next runs


async def test_queued_news_that_grows_too_old_expires(harness: Harness) -> None:
    harness.config = make_config(max_posts_per_run=0)
    await first_run(harness)
    await second_run_with_news(harness)
    assert harness.telegram.sent() == []
    harness.config = make_config(max_posts_per_run=10)
    harness.clock.advance(hours=7)
    await harness.run()
    assert harness.telegram.sent() == []
    assert "expired" in set((await statuses(harness)).values())


async def test_a_new_source_starts_with_a_baseline(harness: Harness) -> None:
    await first_run(harness)
    extra = "https://extra.example/rss"
    harness.config = make_config([*default_sources(), source("test-extra", extra)])
    harness.server.add(
        extra,
        rss(
            [
                {
                    "title": "Gold prices steady after the holiday",
                    "link": "https://extra.example/1",
                }
            ]
        ),
    )
    harness.clock.advance(minutes=15)
    await harness.run()
    assert harness.telegram.sent() == []
    assert (await statuses(harness))["Gold prices steady after the holiday"] == "baseline"


# ------------------------------------------------------------------ dry run


async def test_dry_run_previews_and_sends_nothing(harness: Harness) -> None:
    harness.mode = PublishMode.DRY_RUN
    await first_run(harness)
    await second_run_with_news(harness)
    assert harness.telegram.calls == []  # not even getMe or getUpdates
    previews = [o for o in harness.output if o.startswith("=== [dry-run]")]
    assert len(previews) == PUBLISHABLE and "<b>OPEC+ agrees" in "".join(previews)
    found = await statuses(harness)
    assert found[OPEC] == "previewed"
    # a second dry run shows nothing again, and a later real run never sends a previewed item
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len([o for o in harness.output if o.startswith("=== [dry-run]")]) == 4
    harness.mode = PublishMode.TEST
    harness.clock.advance(minutes=15)
    await harness.run()
    assert harness.telegram.sent() == []


# ------------------------------------------------------------------ broken sources


async def test_broken_sources_never_stop_the_others(harness: Harness) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    await first_run(harness)
    harness.server.routes[WIRE_URL] = timeout
    harness.server.add(BANK_URL, feed("not_a_feed.html"), headers={"content-type": "text/html"})
    broken = "https://broken.example/rss"
    harness.config = make_config([*default_sources(), source("test-500", broken)])
    harness.server.add(broken, b"oops", status=500)
    harness.server.add(MULTI_URL, rss(later_multi_items()))
    harness.clock.advance(minutes=15)
    summary = await harness.run()
    assert summary.status is RunStatus.PARTIAL
    assert summary.sources["test-wire"]["ok"] is False
    assert "timeout" in summary.sources["test-wire"]["error"]
    assert summary.sources["test-bank"]["ok"] is False  # not a feed (an HTML page)
    assert "FeedParseError" in summary.sources["test-bank"]["error"]
    assert "HTTP 500" in summary.sources["test-500"]["error"]
    assert summary.sources["test-multi"]["ok"] is True
    assert len(harness.telegram.sent()) == PUBLISHABLE  # the healthy source still published
    async with harness.repos() as repos:
        logs = (await repos.session.scalars(sa.select(SystemLog.event))).all()
        health = await repos.session.get(SourceHealth, "test-wire")
    assert logs.count("source_failed") == 3
    assert health is not None and health.consecutive_failures == 1 and health.last_error


async def test_failing_source_opens_its_circuit(harness: Harness) -> None:
    await first_run(harness)
    harness.server.add(WIRE_URL, b"err", status=503)
    for _ in range(4):
        harness.clock.advance(minutes=15)
        await harness.run()
    async with harness.repos() as repos:
        health = await repos.session.get(SourceHealth, "test-wire")
    assert health is not None and health.state == "open"
    harness.clock.advance(minutes=5)
    summary = await harness.run()
    assert summary.sources["test-wire"] == {"skipped": "circuit_open"}


# ------------------------------------------------------------------ Telegram outcomes


async def test_bot_not_admin_is_a_clear_error_and_nothing_is_sent(harness: Harness) -> None:
    harness.telegram.member_status = "member"
    await harness.run()
    await second_run_with_news(harness)
    assert harness.telegram.sent() == []
    async with harness.repos() as repos:
        log = await repos.session.scalar(
            sa.select(SystemLog).where(SystemLog.event == "publish_setup_failed")
        )
        pending = await repos.jobs.counts(Stage.PUBLISH)
    assert log is not None and "not an admin" in str(log.context)
    assert pending == {"pending": 4}  # kept for when the bot is made admin
    harness.telegram.member_status = "administrator"
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len(harness.telegram.sent()) == PUBLISHABLE


async def test_uncertain_send_is_never_repeated(harness: Harness) -> None:
    await first_run(harness)
    harness.telegram.fail("sendMessage", uncertain())
    await second_run_with_news(harness)
    assert len(harness.telegram.sent()) == PUBLISHABLE  # 1 uncertain attempt + 3 sent
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len(harness.telegram.sent()) == PUBLISHABLE
    assert list((await statuses(harness)).values()).count("uncertain") == 1


async def test_definite_failure_is_retried_then_given_up(harness: Harness) -> None:
    harness.config = make_config(max_posts_per_run=1)
    await first_run(harness)
    for _ in range(3):
        harness.telegram.fail("sendMessage", not_sent(400, "Bad Request: message is too long"))
    await second_run_with_news(harness)
    assert list((await statuses(harness)).values()).count("failed") == 1  # 400 = permanent


async def test_channel_level_error_stops_publishing(harness: Harness) -> None:
    await first_run(harness)
    harness.telegram.fail("sendMessage", not_sent(403, "Forbidden: bot was kicked"))
    await second_run_with_news(harness)
    assert len(harness.telegram.sent()) == 1  # stopped after the first refusal
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len(harness.telegram.sent()) == 5  # the refused one was not "used up"


async def test_rate_limit_stops_the_run_and_resumes_later(harness: Harness) -> None:
    await first_run(harness)
    harness.telegram.fail("sendMessage", TelegramRateLimited(120, "Too Many Requests"))
    await second_run_with_news(harness)
    assert len(harness.telegram.sent()) == 1
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len([s for s in (await statuses(harness)).values() if s == "published"]) == 4


async def test_a_crashed_claim_becomes_uncertain(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    async with harness.repos() as repos:
        post = await repos.session.scalar(sa.select(PublishedPost).limit(1))
        assert post is not None
        post.status = "claimed"
        post.claimed_at = harness.clock.now()
        await repos.commit()
    harness.clock.advance(minutes=30)
    await harness.run()
    async with harness.repos() as repos:
        post2 = await repos.session.get(PublishedPost, post.id)
    assert post2 is not None and post2.status == "uncertain"


# ------------------------------------------------------------------ locking / queue


async def test_a_dead_run_lock_expires(harness: Harness) -> None:
    async with harness.repos() as repos:
        assert await repos.locks.acquire("pipeline", "crashed-run", NOW, timedelta(minutes=20))
        await repos.commit()
    assert (await harness.run()).status is RunStatus.SKIPPED_LOCKED
    harness.clock.advance(minutes=21)
    assert (await harness.run()).status is RunStatus.OK


async def test_publish_jobs_are_recorded(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    async with harness.repos() as repos:
        jobs = (
            await repos.session.scalars(
                sa.select(ProcessingJob).where(ProcessingJob.stage == "publish")
            )
        ).all()
    assert len(jobs) == PUBLISHABLE and {j.status for j in jobs} == {"done"}
    assert all(j.details and j.details.get("message_ids") for j in jobs)


async def test_a_reused_headline_is_a_new_event_every_time(harness: Harness) -> None:
    """The Fed gives every decision the same headline and text: only the date differs."""
    fed = "https://fed.example/rss"

    def statement(n: int, when: datetime) -> dict[str, Any]:
        text = "Federal Reserve issues FOMC statement"
        return {"title": text, "desc": text, "link": f"https://fed.example/{n}", "when": when}

    old = [statement(1, NOW - timedelta(days=90)), statement(2, NOW - timedelta(days=45))]
    harness.config = make_config(
        [source("fed", fed, market="macro", source_type="official_central_bank")]
    )
    harness.server.add(fed, rss(old))
    await first_run(harness)
    harness.clock.advance(minutes=15)
    harness.server.add(fed, rss([statement(3, harness.clock.now()), *old]))
    await harness.run()
    assert len(harness.telegram.sent()) == 1
    # the same text minutes later IS a copy
    harness.clock.advance(minutes=15)
    harness.server.add(fed, rss([statement(4, harness.clock.now())]))
    await harness.run()
    assert len(harness.telegram.sent()) == 1
