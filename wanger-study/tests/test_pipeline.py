"""Integration: fixture RSS → articles → classify → screen → dedup → Telegram (fake). In-memory SQLite;
tests/test_postgres.py runs the same flows on a real PostgreSQL."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa

from wanger_study.core.telegram.client import TelegramRateLimited
from wanger_study.db.tables import Article, ProcessingJob, PublishedPost, SourceHealth, SystemLog
from wanger_study.domain.enums import PublishMode, RunStatus, Stage

from .conftest import (
    AMBIGUOUS,
    BASELINE,
    FEE,
    FEES,
    FULL,
    FUND_URL,
    GOV_URL,
    NOW,
    OVER,
    PERSIAN,
    PUBLISHABLE,
    ROLLING,
    UNI_URL,
    VISA,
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
    h.server.add(FUND_URL, rss(later_items()))
    h.clock.advance(minutes=15)
    await h.run()


# ------------------------------------------------------------------ first run / flood


async def test_first_run_stores_everything_and_publishes_nothing(harness: Harness) -> None:
    await first_run(harness)
    assert harness.telegram.sent() == []
    found = await statuses(harness)
    assert set(found.values()) == {"baseline"}, found  # the old item too: baseline wins
    assert len(found) == 6
    # every stored item has its category, country and deadline, even when it is never published
    row = (await articles(harness))["Applications open for the Example Master's Scholarship 2027"]
    assert (row.category, row.countries, row.levels) == ("scholarship", ["GB"], ["master"])
    assert row.deadline_key == "exact|2027|3|31||"


async def test_only_news_that_arrives_later_is_published(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    found = await statuses(harness)
    for title in (FULL, ROLLING, FEES, PERSIAN):
        assert found[title] == "published", (title, (await articles(harness))[title].status_reason)
    assert found["Too old: applications for the scholarship are open"] == "stale"
    assert found[BASELINE] == "baseline"
    sent = [p["text"] for p in harness.telegram.sent()]
    assert len(sent) == PUBLISHABLE
    assert next(t for t in sent if "Fully funded" in t) == (
        "🎓 <b>Fully funded master's scholarships for international students</b>\n\n"
        "🌍 کشور: 🇩🇪 آلمان | مقطع: کارشناسی ارشد\n"
        "📝 The scholarship covers full tuition and a monthly stipend of 992 euros. "
        "Applicants must have a bachelor's degree. Iranian citizens are eligible.\n"
        "💰 پوشش مالی: «The scholarship covers full tuition and a monthly stipend of 992 euros.»\n"
        "✅ شرایط اصلی: «Iranian citizens are eligible.» / "
        "«Applicants must have a bachelor's degree.»\n"
        "⏰ ددلاین: ۳۱ ژانویه ۲۰۲۷ (۱۱ بهمن ۱۴۰۵) — ۴۴ روز مانده؛ ساعت ۲۳:۵۹ به وقت CET\n"
        "📌 وضعیت: رسمی\n"
        '🔗 منبع: <a href="https://fund.example/n/3">Example Scholarship Agency</a>\n'
        "#بورسیه #تحصیل_در_آلمان\n\n"
        "ℹ️ پیش از اقدام، شرایط را در سایت رسمی بررسی کنید."
    )
    payload = harness.telegram.sent()[0]
    assert payload["chat_id"] == -1001234567890 and payload["parse_mode"] == "HTML"
    assert all(t.endswith("پیش از اقدام، شرایط را در سایت رسمی بررسی کنید.") for t in sent)


async def test_what_is_held_expired_and_rejected(harness: Harness) -> None:
    await first_run(harness)
    await second_run_with_news(harness)
    rows = await articles(harness)
    assert (rows[VISA].status, rows[VISA].status_reason) == ("held", "category:visa")
    assert rows[AMBIGUOUS].status == "held"
    assert rows[AMBIGUOUS].status_reason == "deadline_ambiguous:03/04/2027"
    assert rows[OVER].status == "expired"
    assert {t: r.status_reason for t, r in rows.items() if r.status == "rejected"} == {
        FEE: "upfront_fee:processing fee",
        "Star singer opens the new campus theatre": "not_study_news",
    }
    for _ in range(3):  # a held item never slips out later
        harness.clock.advance(minutes=15)
        await harness.run()
    assert len(harness.telegram.sent()) == PUBLISHABLE


async def test_unofficial_news_always_waits(harness: Harness) -> None:
    blog = "https://blog.example/rss"
    extra = source("test-blog", blog, source_type="blog", country=None)
    harness.config = make_config([*default_sources(), extra])
    harness.server.add(blog, rss([{"title": "An old blog post", "link": "https://blog.example/0"}]))
    await first_run(harness)
    title = "Fully funded scholarships in Italy: apply now"
    harness.server.add(
        blog,
        rss([{"title": title, "link": "https://blog.example/1", "desc": "Deadline: 1 May 2027."}]),
    )
    harness.clock.advance(minutes=15)
    await harness.run()
    row = (await articles(harness))[title]
    assert (row.status, row.status_reason, row.countries) == ("held", "unofficial_source", ["IT"])
    assert harness.telegram.sent() == []


# ------------------------------------------------------------------ deadlines over time


async def test_the_deadline_is_checked_again_before_sending(harness: Harness) -> None:
    """Queued while open, over when its turn comes."""
    harness.config = make_config(max_posts_per_run=0)
    await first_run(harness)
    item = {"title": FULL, "link": "https://fund.example/x"}
    harness.server.add(FUND_URL, rss([{**item, "desc": "Application deadline: 20 December 2026."}]))
    harness.clock.advance(minutes=15)
    await harness.run()
    assert (await statuses(harness))[FULL] == "queued"
    harness.config = make_config(max_posts_per_run=5)
    harness.clock.advance(hours=60)  # younger than 72 hours, but the deadline has passed
    await harness.run()
    row = (await articles(harness))[FULL]
    assert (row.status, row.status_reason) == ("expired", "the deadline has passed")
    assert harness.telegram.sent() == []


async def _serve_deadline(harness: Harness, text: str, **changes: str) -> None:
    item = {"title": FULL, "link": "https://fund.example/x", "desc": text, **changes}
    harness.server.add(FUND_URL, rss([item]))
    harness.clock.advance(minutes=15)
    await harness.run()


async def test_a_changed_deadline_of_a_waiting_item_goes_to_the_owner(harness: Harness) -> None:
    harness.config = make_config(max_posts_per_run=0)
    await first_run(harness)
    await _serve_deadline(harness, "Application deadline: 31 January 2027.")
    harness.config = make_config(max_posts_per_run=5)
    await _serve_deadline(harness, "Application deadline: 15 February 2027.")
    row = (await articles(harness))[FULL]
    assert (row.status, row.status_reason) == ("held", "deadline_changed")
    assert row.deadline_key == "exact|2027|2|15||"
    async with harness.repos() as repos:
        history = await repos.deadlines.history(row.id)
    assert [(d.day, d.superseded_at is not None) for d in history] == [(31, True), (15, False)]
    assert harness.telegram.sent() == []


async def test_a_deadline_changed_after_posting_is_corrected_once(harness: Harness) -> None:
    await first_run(harness)
    await _serve_deadline(harness, "Application deadline: 31 January 2027.")
    assert len(harness.telegram.sent()) == 1
    for _ in range(2):
        await _serve_deadline(harness, "Application deadline: 15 February 2027.")
    row = (await articles(harness))[FULL]
    assert (row.status, row.revision) == ("published", 1)
    post, correction = harness.telegram.sent()
    assert "reply_parameters" not in post
    assert correction["reply_parameters"] == {
        "message_id": 1001,
        "allow_sending_without_reply": True,
    }
    assert "اصلاح ددلاین" in correction["text"]
    assert "❌ پیش‌تر: ۳۱ ژانویه ۲۰۲۷" in correction["text"]
    assert "✅ اکنون: ۱۵ فوریه ۲۰۲۷" in correction["text"]
    async with harness.repos() as repos:
        logs = (await repos.session.scalars(sa.select(SystemLog.event))).all()
    assert logs.count("deadline_changed") == 1


async def test_another_edit_of_a_known_item_changes_nothing(harness: Harness) -> None:
    await first_run(harness)
    await _serve_deadline(harness, "Application deadline: 31 January 2027.")
    await _serve_deadline(harness, "The deadline for applications is 31 January 2027. Good luck!")
    assert (await articles(harness))[FULL].status == "published"
    assert len(harness.telegram.sent()) == 1


async def test_the_same_call_with_another_deadline_goes_to_the_owner(harness: Harness) -> None:
    await first_run(harness)
    await _serve_deadline(harness, "Application deadline: 31 January 2027.")
    # a new entry: another address, another date
    await _serve_deadline(
        harness, "Application deadline: 28 February 2027.", link="https://fund.example/y"
    )
    async with harness.repos() as repos:
        rows = (
            await repos.session.scalars(sa.select(Article).where(Article.title_original == FULL))
        ).all()
    assert [r.status for r in rows] == ["published", "held"]
    assert (rows[1].status_reason or "").startswith(f"deadline_changed:#{rows[0].id}")
    assert len(harness.telegram.sent()) == 1


# ------------------------------------------------------------------ duplicates and limits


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
    assert any(r.startswith("near/") for r in reasons)
    sent = " ".join(p["text"] for p in harness.telegram.sent())
    assert "studentships" not in sent and "Example Master" not in sent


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
    harness.clock.advance(hours=73)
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
                    "title": "New scholarships announced after the holiday",
                    "link": "https://extra.example/1",
                }
            ]
        ),
    )
    harness.clock.advance(minutes=15)
    await harness.run()
    assert harness.telegram.sent() == []
    assert (await statuses(harness))["New scholarships announced after the holiday"] == "baseline"


# ------------------------------------------------------------------ dry run


async def test_dry_run_previews_and_sends_nothing(harness: Harness) -> None:
    harness.mode = PublishMode.DRY_RUN
    await first_run(harness)
    await second_run_with_news(harness)
    assert harness.telegram.calls == []  # not even getMe
    previews = [o for o in harness.output if o.startswith("=== [dry-run]")]
    assert len(previews) == PUBLISHABLE and "<b>Fully funded" in "".join(previews)
    found = await statuses(harness)
    assert found[FULL] == "previewed"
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
    harness.server.routes[UNI_URL] = timeout
    harness.server.add(GOV_URL, feed("not_a_feed.html"), headers={"content-type": "text/html"})
    broken = "https://broken.example/rss"
    harness.config = make_config([*default_sources(), source("test-500", broken)])
    harness.server.add(broken, b"oops", status=500)
    harness.server.add(FUND_URL, rss(later_items()))
    harness.clock.advance(minutes=15)
    summary = await harness.run()
    assert summary.status is RunStatus.PARTIAL
    assert summary.sources["test-uni"]["ok"] is False
    assert "timeout" in summary.sources["test-uni"]["error"]
    assert summary.sources["test-gov"]["ok"] is False  # not a feed (an HTML page)
    assert "FeedParseError" in summary.sources["test-gov"]["error"]
    assert "HTTP 500" in summary.sources["test-500"]["error"]
    assert summary.sources["test-fund"]["ok"] is True
    assert len(harness.telegram.sent()) == PUBLISHABLE  # the healthy source still published
    async with harness.repos() as repos:
        logs = (await repos.session.scalars(sa.select(SystemLog.event))).all()
        health = await repos.session.get(SourceHealth, "test-uni")
    assert logs.count("source_failed") == 3
    assert health is not None and health.consecutive_failures == 1 and health.last_error


async def test_failing_source_opens_its_circuit(harness: Harness) -> None:
    await first_run(harness)
    harness.server.add(UNI_URL, b"err", status=503)
    for _ in range(4):
        harness.clock.advance(minutes=15)
        await harness.run()
    async with harness.repos() as repos:
        health = await repos.session.get(SourceHealth, "test-uni")
    assert health is not None and health.state == "open"
    harness.clock.advance(minutes=5)
    summary = await harness.run()
    assert summary.sources["test-uni"] == {"skipped": "circuit_open"}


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
    assert len(harness.telegram.sent()) == PUBLISHABLE + 1  # the refused one was not "used up"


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


async def test_a_reused_headline_is_a_new_event_every_year(harness: Harness) -> None:
    """Institutions give every year's call the same headline and text: only the date differs."""
    url = "https://call.example/rss"

    def call(n: int, when: datetime) -> dict[str, Any]:
        text = "Applications for our scholarship are now open"
        return {"title": text, "desc": text, "link": f"https://call.example/{n}", "when": when}

    old = [call(1, NOW - timedelta(days=730)), call(2, NOW - timedelta(days=365))]
    harness.config = make_config([source("call", url)])
    harness.server.add(url, rss(old))
    await first_run(harness)
    harness.clock.advance(minutes=15)
    harness.server.add(url, rss([call(3, harness.clock.now()), *old]))
    await harness.run()
    assert len(harness.telegram.sent()) == 1
    # the same text minutes later IS a copy
    harness.clock.advance(minutes=15)
    harness.server.add(url, rss([call(4, harness.clock.now())]))
    await harness.run()
    assert len(harness.telegram.sent()) == 1


async def test_owner_approval_is_checked_again_at_the_last_gate(harness: Harness) -> None:
    """Even an item that somehow got into the queue cannot be sent without the owner."""
    await first_run(harness)
    await second_run_with_news(harness)
    async with harness.repos() as repos:
        row = await repos.session.scalar(sa.select(Article).where(Article.title_original == VISA))
        assert row is not None
        row.status = "queued"
        await repos.jobs.enqueue(row.id, Stage.PUBLISH, harness.clock.now(), 99)
        await repos.commit()
    await harness.run()
    assert len(harness.telegram.sent()) == PUBLISHABLE
    assert (await statuses(harness))[VISA] == "held"
