"""Integration: fixture RSS → articles → gaming rules → dedup → Telegram (fake). In-memory SQLite;
tests/test_postgres.py runs the same flows on a real PostgreSQL."""

from __future__ import annotations

from datetime import timedelta

import httpx
import sqlalchemy as sa

from wanger_gaming.adapters.telegram.client import TelegramRateLimited
from wanger_gaming.db.repositories import ORIGINAL_LANGUAGE, idempotency_key
from wanger_gaming.db.tables import Article, ProcessingJob, PublishedPost, SourceHealth, SystemLog
from wanger_gaming.domain.enums import PublishMode, RunStatus, Stage

from .conftest import (
    GAMES_URL,
    MIXED_URL,
    NOW,
    OFFICIAL_URL,
    Harness,
    default_sources,
    feed,
    later_items,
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
    h.server.add(MIXED_URL, rss(later_items()))
    h.clock.advance(minutes=15)
    await h.run()


# ------------------------------------------------------------------ first run / flood


async def test_first_run_stores_everything_and_publishes_nothing(harness: Harness) -> None:
    await first_run(harness)
    assert harness.telegram.sent() == []
    found = await statuses(harness)
    assert set(found.values()) == {"baseline"}, found  # the old item too: baseline wins
    assert len(found) == 6
    # every stored item is classified, even when it is never published
    by_title = await articles(harness)
    assert by_title["Hollow Knight: Silksong gets free DLC Steelslayer in 2027"].event_type == "dlc"
    assert by_title["Gran Turismo 8 is out now on PS5"].platforms == ["playstation"]


async def test_only_news_that_arrives_later_is_published(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    found = await statuses(harness)
    assert found["Fable delayed to February 2027 on PS5 and Xbox Series X"] == "published"
    assert found["Hollow Knight: Silksong gets free DLC Steelslayer in 2028"] == "published"
    assert found["A tiny studio announces its first co-op game"] == "published"
    assert found["Mortal Shell 2 sales top 1 million copies on Steam"] == "published"
    assert found["Too old: a game story from last week"] == "stale"
    assert found["Baseline game item already in the feed"] == "baseline"
    sent = [p["text"] for p in harness.telegram.sent()]
    assert len(sent) == 4
    fable = next(t for t in sent if "Fable" in t)
    assert fable == (
        "⏳ <b>Fable delayed to February 2027 on PS5 and Xbox Series X</b>\n\n"
        "🕹 پلتفرم: PS5, Xbox Series X|S\n"
        "📌 وضعیت: گزارش\n"
        "📰 منبع: Example Mixed\n"
        '🔗 <a href="https://mixed.example/n/4">mixed.example</a>\n\n'
        "#Fable #PlayStation #Xbox"
    )
    payload = harness.telegram.sent()[0]
    assert payload["chat_id"] == -1001234567890 and payload["parse_mode"] == "HTML"
    assert any(t.endswith("#Gaming") for t in sent)  # no known series or platform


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
    assert "in 2027</b>" not in sent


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
    harness.config = make_config([*default_sources(), source("test-extra", extra)])
    harness.server.add(
        extra,
        rss(
            [
                {
                    "title": "A new source reveals its first game",
                    "link": "https://extra.example/1",
                }
            ]
        ),
    )
    harness.clock.advance(minutes=15)
    await harness.run()
    assert harness.telegram.sent() == []
    assert (await statuses(harness))["A new source reveals its first game"] == "baseline"


# ------------------------------------------------------------------ the gaming rules


async def test_what_the_rules_stop_is_stored_with_a_reason_and_never_queued(
    harness: Harness,
) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    found = await articles(harness)
    expected = {
        "Avengers: Doomsday hits $1 billion": ("irrelevant", "offtopic_title"),
        "GTA 6 guide: all gun locations": ("filtered", "guide"),
        "Fable studio lays off 50 people": ("held", "sensitive:layoffs"),
        "GTA 6 PC torrent is online": ("filtered", "forbidden"),
    }
    for title, (status, reason) in expected.items():
        assert (found[title].status, found[title].status_reason) == (status, reason)
    async with harness.repos() as repos:
        queued = set(
            (
                await repos.session.scalars(
                    sa.select(ProcessingJob.article_id).where(ProcessingJob.stage == "publish")
                )
            ).all()
        )
    assert not queued & {found[title].id for title in expected}
    harness.clock.advance(minutes=15)
    await harness.run()  # and a later run does not pick them up either
    sent = " ".join(p["text"] for p in harness.telegram.sent())
    assert not any(title.split()[-1] in sent for title in ("billion", "torrent", "people"))


async def test_an_official_source_is_labelled_official(harness: Harness) -> None:
    await first_run(harness)
    item = {"title": "Astro Bot 2 is out now on PS5", "link": "https://platform.example/blog/x"}
    harness.server.add(OFFICIAL_URL, rss([item]))
    harness.clock.advance(minutes=15)
    await harness.run()
    (post,) = harness.telegram.sent()
    assert "📌 وضعیت: رسمی" in post["text"]


async def test_off_topic_items_do_not_use_up_a_source_allowance(harness: Harness) -> None:
    await first_run(harness)
    limited = [
        s.model_copy(
            update={"rate_limit": s.rate_limit.model_copy(update={"max_new_items_per_hour": 6})}
        )
        for s in default_sources()
    ]
    harness.config = make_config(limited)
    await second_run_with_news(harness)
    # 6 = the four published items and two duplicates; the film, the guide … did not count
    assert len(harness.telegram.sent()) == 4


async def test_the_post_key_has_the_language(harness: Harness) -> None:
    """Phase 2 posts every language of one item to the same test channel."""
    await first_run(harness)
    await second_run_with_news(harness)
    async with harness.repos() as repos:
        post = await repos.session.scalar(sa.select(PublishedPost).limit(1))
        assert post is not None and post.language == ORIGINAL_LANGUAGE
        keys = {
            idempotency_key(post.article_id or 0, post.channel_id, lang) for lang in ("fa", "en")
        }
    assert len(keys | {post.idempotency_key}) == 3


# ------------------------------------------------------------------ dry run


async def test_dry_run_previews_and_sends_nothing(harness: Harness) -> None:
    harness.mode = PublishMode.DRY_RUN
    await first_run(harness)
    await second_run_with_news(harness)
    assert harness.telegram.calls == []  # not even getMe
    previews = [o for o in harness.output if o.startswith("=== [dry-run]")]
    assert len(previews) == 4 and "<b>Fable delayed" in "".join(previews)
    found = await statuses(harness)
    assert found["Fable delayed to February 2027 on PS5 and Xbox Series X"] == "previewed"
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
    harness.server.routes[GAMES_URL] = timeout
    harness.server.add(OFFICIAL_URL, feed("not_a_feed.html"), headers={"content-type": "text/html"})
    broken = "https://broken.example/rss"
    harness.config = make_config([*default_sources(), source("test-500", broken)])
    harness.server.add(broken, b"oops", status=500)
    harness.server.add(MIXED_URL, rss(later_items()))
    harness.clock.advance(minutes=15)
    summary = await harness.run()
    assert summary.status is RunStatus.PARTIAL
    assert summary.sources["test-games"]["ok"] is False
    assert "timeout" in summary.sources["test-games"]["error"]
    assert summary.sources["test-official"]["ok"] is False  # not a feed (an HTML page)
    assert "FeedParseError" in summary.sources["test-official"]["error"]
    assert "HTTP 500" in summary.sources["test-500"]["error"]
    assert summary.sources["test-mixed"]["ok"] is True
    assert len(harness.telegram.sent()) == 4  # the healthy source still published
    async with harness.repos() as repos:
        logs = (await repos.session.scalars(sa.select(SystemLog.event))).all()
        health = await repos.session.get(SourceHealth, "test-games")
    assert logs.count("source_failed") == 3
    assert health is not None and health.consecutive_failures == 1 and health.last_error


async def test_failing_source_opens_its_circuit(harness: Harness) -> None:
    await first_run(harness)
    harness.server.add(GAMES_URL, b"err", status=503)
    for _ in range(4):
        harness.clock.advance(minutes=15)
        await harness.run()
    async with harness.repos() as repos:
        health = await repos.session.get(SourceHealth, "test-games")
    assert health is not None and health.state == "open"
    harness.clock.advance(minutes=5)
    summary = await harness.run()
    assert summary.sources["test-games"] == {"skipped": "circuit_open"}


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


# ------------------------------------------------------------------ database size


async def test_old_logs_and_texts_go_but_an_old_item_never_looks_new_again(
    harness: Harness,
) -> None:
    await first_run(harness)
    async with harness.repos() as repos:
        await repos.logs.add("info", "an_old_log", NOW, None)
        await repos.commit()
        before = await repos.session.scalar(sa.select(sa.func.count()).select_from(Article))
    harness.clock.advance(days=31)
    await harness.run()
    async with harness.repos() as repos:
        rows = (await repos.session.scalars(sa.select(Article))).all()
        events = (await repos.session.scalars(sa.select(SystemLog.event))).all()
    assert len(rows) == before  # the feeds still list the same items: nothing was stored twice
    assert {a.description_original + a.content_original for a in rows} == {""}
    assert all(a.title_original and a.url_key for a in rows)
    assert "an_old_log" not in events and harness.telegram.sent() == []


async def test_the_server_logs_only_runs_that_did_something(harness: Harness) -> None:
    harness.config = make_config(
        [
            s.model_copy(
                update={
                    "rate_limit": s.rate_limit.model_copy(update={"min_fetch_interval_minutes": 10})
                }
            )
            for s in default_sources()
        ]
    )
    for _ in range(5):
        await harness.run(trigger="server")
        harness.clock.advance(minutes=1)
    async with harness.repos() as repos:
        events = (await repos.session.scalars(sa.select(SystemLog.event))).all()
    assert events.count("run_finished") == 1
