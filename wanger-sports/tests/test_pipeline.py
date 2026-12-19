"""Integration: fixture RSS → articles → sport → dedup → Telegram (fake). In-memory SQLite;
tests/test_postgres.py runs the same flows on a real PostgreSQL."""

from __future__ import annotations

from datetime import timedelta

import httpx
import sqlalchemy as sa

from wanger_sports.adapters.telegram.client import TelegramRateLimited
from wanger_sports.db.tables import Article, ProcessingJob, PublishedPost, SourceHealth, SystemLog
from wanger_sports.domain.enums import PublishMode, RunStatus, Stage

from .conftest import (
    FOOTBALL_URL,
    MOTOR_URL,
    MULTI_URL,
    NOW,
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
    # every stored item has its sport, even when it is never published
    by_title = await articles(harness)
    assert by_title["Arsenal beat Chelsea 2-1 in the Premier League"].sport == "football"
    assert by_title["Bagnaia leads MotoGP practice in Valencia"].sport == "motogp"


async def test_only_news_that_arrives_later_is_published(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    found = await statuses(harness)
    assert found["Lakers win as LeBron scores 40 in NBA thriller"] == "published"
    assert found["Arsenal and Chelsea draw 2-2 in the Premier League"] == "published"  # new score
    assert found["Littler wins the world darts title again"] == "published"
    assert found["پرسپولیس در لیگ برتر خلیج فارس استقلال را شکست داد"] == "published"
    assert found["Too old: a story from last week about tennis"] == "stale"
    assert found["Baseline multi item already in the feed"] == "baseline"
    sent = [p["text"] for p in harness.telegram.sent()]
    assert len(sent) == 4
    lakers = next(t for t in sent if "Lakers" in t)
    assert lakers == (
        "📰 <b>Lakers win as LeBron scores 40 in NBA thriller</b>\n\n"
        "📰 منبع: Example Sport\n"
        '🔗 <a href="https://multi.example/n/4">multi.example</a>\n\n'
        "#بسکتبال #NBA"
    )
    payload = harness.telegram.sent()[0]
    assert payload["chat_id"] == -1001234567890 and payload["parse_mode"] == "HTML"
    assert any("#ورزش" in t for t in sent)  # darts: not a listed sport → generic hashtag
    assert any("#فوتبال #لیگ_برتر_ایران" in t for t in sent)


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
    assert "Arsenal beat Chelsea" not in sent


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
    assert len(harness.telegram.sent()) == 4  # the rest waits for the next runs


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
    harness.config = make_config([*default_sources(), source("test-extra", extra, sport="tennis")])
    harness.server.add(
        extra,
        rss(
            [
                {
                    "title": "Sinner wins in Turin after a long final",
                    "link": "https://extra.example/1",
                }
            ]
        ),
    )
    harness.clock.advance(minutes=15)
    await harness.run()
    assert harness.telegram.sent() == []
    assert (await statuses(harness))["Sinner wins in Turin after a long final"] == "baseline"


# ------------------------------------------------------------------ dry run


async def test_dry_run_previews_and_sends_nothing(harness: Harness) -> None:
    harness.mode = PublishMode.DRY_RUN
    await first_run(harness)
    await second_run_with_news(harness)
    assert harness.telegram.calls == []  # not even getMe
    previews = [o for o in harness.output if o.startswith("=== [dry-run]")]
    assert len(previews) == 4 and "<b>Lakers win" in "".join(previews)
    found = await statuses(harness)
    assert found["Lakers win as LeBron scores 40 in NBA thriller"] == "previewed"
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
    harness.server.routes[FOOTBALL_URL] = timeout
    harness.server.add(MOTOR_URL, feed("not_a_feed.html"), headers={"content-type": "text/html"})
    broken = "https://broken.example/rss"
    harness.config = make_config([*default_sources(), source("test-500", broken)])
    harness.server.add(broken, b"oops", status=500)
    harness.server.add(MULTI_URL, rss(later_multi_items()))
    harness.clock.advance(minutes=15)
    summary = await harness.run()
    assert summary.status is RunStatus.PARTIAL
    assert summary.sources["test-football"]["ok"] is False
    assert "timeout" in summary.sources["test-football"]["error"]
    assert summary.sources["test-motor"]["ok"] is False  # not a feed (an HTML page)
    assert "FeedParseError" in summary.sources["test-motor"]["error"]
    assert "HTTP 500" in summary.sources["test-500"]["error"]
    assert summary.sources["test-multi"]["ok"] is True
    assert len(harness.telegram.sent()) == 4  # the healthy source still published
    async with harness.repos() as repos:
        logs = (await repos.session.scalars(sa.select(SystemLog.event))).all()
        health = await repos.session.get(SourceHealth, "test-football")
    assert logs.count("source_failed") == 3
    assert health is not None and health.consecutive_failures == 1 and health.last_error


async def test_failing_source_opens_its_circuit(harness: Harness) -> None:
    await first_run(harness)
    harness.server.add(FOOTBALL_URL, b"err", status=503)
    for _ in range(4):
        harness.clock.advance(minutes=15)
        await harness.run()
    async with harness.repos() as repos:
        health = await repos.session.get(SourceHealth, "test-football")
    assert health is not None and health.state == "open"
    harness.clock.advance(minutes=5)
    summary = await harness.run()
    assert summary.sources["test-football"] == {"skipped": "circuit_open"}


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
    assert len(harness.telegram.sent()) == 4


async def test_uncertain_send_is_never_repeated(harness: Harness) -> None:
    await first_run(harness)
    harness.telegram.fail("sendMessage", uncertain())
    await second_run_with_news(harness)
    assert len(harness.telegram.sent()) == 4  # 1 uncertain attempt + 3 sent
    harness.clock.advance(minutes=15)
    await harness.run()
    assert len(harness.telegram.sent()) == 4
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
    assert len(jobs) == 4 and {j.status for j in jobs} == {"done"}
    assert all(j.details and j.details.get("message_ids") for j in jobs)
