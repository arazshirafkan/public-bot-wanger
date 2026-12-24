"""Failures: rate limits (spec §4: queue + RetryAfter), retries with backoff and dead letters
the admins see, a crash between "claim" and "record", stuck jobs, the polling inbox, the
GitHub Actions fallback and its heartbeat rule."""

from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa

from tests.conftest import DEST_ID, OWNER, SOURCE_ID, Harness
from tests.fakes import FakeTelegram
from wanger_rapnews.core.heartbeat import Heartbeat
from wanger_rapnews.core.telegram_client import TelegramNotSent
from wanger_rapnews.enums import JobStatus, SendStatus
from wanger_rapnews.ingestion.inbox import OFFSET_KEY
from wanger_rapnews.observability.metrics import heartbeat_key
from wanger_rapnews.serve import run_once
from wanger_rapnews.storage.models import ProcessingJob, PublishedPost
from wanger_rapnews.storage.repositories import short_id


def _not_sent(description: str) -> TelegramNotSent:
    return TelegramNotSent(description, code=400, description=f"Bad Request: {description}")


async def test_rate_limit_waits_and_publishes_once(ready: Harness) -> None:
    h = ready
    h.tg.rate_limit_next("sendMessage", 40)
    await h.deliver(h.u.post(h.source(), 10, text="خبر"))
    await h.run()  # the 429 asks for 40 s: not waited for in place, the job is rescheduled
    assert h.destination() == []
    async with h.rt.db.tx() as repos:
        job = await repos.session.scalar(
            sa.select(ProcessingJob).where(ProcessingJob.kind == "publish")
        )
        assert job is not None and job.attempts == 0  # a 429 does not use up an attempt
        assert job.run_after >= h.clock.now() + timedelta(seconds=40)
    await h.run(horizon=60)
    assert len(h.destination()) == 1
    assert (await h.post(SOURCE_ID, 10)).processing_status == "published"


async def test_failures_retry_then_become_a_dead_letter_and_retry_works(ready: Harness) -> None:
    h = ready
    h.tg.fail_next("sendMessage", _not_sent("not enough rights to send text messages"), times=5)
    await h.deliver(h.u.post(h.source(), 11, text="خبر"))
    await h.run(horizon=3600)
    post = await h.post(SOURCE_ID, 11)
    assert post.processing_status == "failed"
    sends = [m for m, p in h.tg.calls if m == "sendMessage" and p["chat_id"] == DEST_ID]
    assert len(sends) == 5  # max_attempts, with backoff in between
    assert any(m.get("text", "").startswith("🛑") for m in h.tg.sent(OWNER))
    failed = (await h.command(OWNER, "/failed"))[0]
    assert short_id(post.id) in failed
    reply = (await h.command(OWNER, f"/retry {short_id(post.id)}"))[0]
    assert reply.startswith("🔁")
    await h.run()
    assert len(h.destination()) == 1
    assert (await h.post(SOURCE_ID, 11)).processing_status == "published"


async def test_no_destination_waits_without_losing_the_post(h: Harness) -> None:
    h.tg.add_channel(SOURCE_ID, "rap_source", "Rap Source")
    await h.command(OWNER, "/addsourcechannel @rap_source")
    await h.deliver(h.u.post(h.source(), 12, text="خبر زودهنگام"))
    await h.run()
    # D-51: it waits unprocessed for its channel (no AI is asked for a channel that does not
    # exist); it used to wait processed ("approved")
    assert (await h.post(SOURCE_ID, 12)).processing_status == "received"
    h.tg.add_channel(DEST_ID, "rap_dest", "Rap Dest")
    await h.command(OWNER, "/setdestination @rap_dest")
    await h.run()
    assert len(h.destination()) == 1


async def test_a_crash_between_claim_and_record_becomes_uncertain(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 13, text="خبر"))
    await h.run()
    post = await h.post(SOURCE_ID, 13)
    async with h.rt.db.tx() as repos:  # what a crash right after the claim leaves behind
        row = await repos.published.claim(
            key=f"post:{post.id}:0", post_id=post.id, kind="post", chat_id=DEST_ID,
            method="sendMessage", now=h.clock.now(), max_attempts=5,
        )  # fmt: skip
        assert row is not None
    h.clock.advance(16 * 60)
    result = await h.rt.scheduler.tick()
    assert result["stale_claims"] == 1
    assert (await h.post(SOURCE_ID, 13)).processing_status == "uncertain"
    await h.command(OWNER, "/resume")
    await h.run(horizon=3600)
    assert h.destination() == []  # never re-sent: it may already be in the channel
    assert any("نیمه‌کاره" in m.get("text", "") for m in h.tg.sent(OWNER))
    async with h.rt.db.tx() as repos:
        statuses = [r.status for r in await repos.session.scalars(sa.select(PublishedPost))]
    assert SendStatus.UNCERTAIN.value in statuses


async def test_stuck_jobs_go_back_to_the_queue(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 14, text="خبر"))
    await h.run()
    async with h.rt.db.tx() as repos:
        job = await repos.session.scalar(
            sa.select(ProcessingJob).where(ProcessingJob.kind == "publish")
        )
        assert job is not None
        job.status, job.locked_by, job.locked_at = "running", "dead-worker", h.clock.now()
    h.clock.advance(300)
    assert (await h.rt.scheduler.tick())["stuck_jobs"] == 1
    async with h.rt.db.tx() as repos:
        job = await repos.session.scalar(
            sa.select(ProcessingJob).where(ProcessingJob.kind == "publish")
        )
        assert job is not None and job.status == JobStatus.PENDING.value
    await h.command(OWNER, "/resume")
    await h.run()
    assert len(h.destination()) == 1


async def test_polling_stores_updates_before_moving_the_offset(ready: Harness) -> None:
    h = ready
    poller = h.rt.poller
    assert poller is not None
    h.tg.updates = [h.u.post(h.source(), 20, text="از getUpdates"),
                    h.u.post(h.source(), 21, text="دومی")]  # fmt: skip
    stored = await poller.poll_once(wait=0)
    assert stored == 2
    async with h.rt.db.tx() as repos:
        offset = await repos.settings.get(OFFSET_KEY)
    assert offset == h.tg.updates[-1]["update_id"] + 1
    assert await poller.poll_once(wait=0) == 0  # confirmed: Telegram drops them
    assert h.tg.updates == []
    await h.run()
    assert len(h.destination()) == 2


async def test_polling_removes_a_webhook_that_blocks_it(ready: Harness) -> None:
    h = ready
    poller = h.rt.poller
    assert poller is not None
    h.tg.webhook = {"url": "https://example.com/hook"}
    h.tg.updates = [h.u.post(h.source(), 22, text="x")]
    assert await poller.poll_once(wait=0) == 0  # 409 → deleteWebhook
    assert h.tg.webhook["url"] == ""
    assert await poller.poll_once(wait=0) == 1


async def test_run_once_stands_by_while_the_server_is_alive(ready: Harness) -> None:
    h = ready
    now = h.clock.now()
    async with h.rt.db.tx() as repos:
        for role in ("app", "worker", "scheduler"):
            await repos.settings.set(heartbeat_key(role), Heartbeat(at=now).as_dict(), now)
    h.tg.updates = [h.u.post(h.source(), 30, text="x")]
    summary = await run_once(h.rt, trigger="cron", max_seconds=5)
    assert summary["status"] == "skipped_server"
    assert not [m for m, _ in h.tg.calls if m == "getUpdates"]
    h.clock.advance(10 * 60)  # the server went quiet: the fallback takes over
    summary = await run_once(h.rt, trigger="cron", max_seconds=5)
    assert summary["status"] == "ok" and summary["telegram"] == {"stored": 1}
    assert len(h.destination()) == 1


async def test_run_once_does_only_the_roles_that_are_down(ready: Harness) -> None:
    h = ready
    now = h.clock.now()
    async with h.rt.db.tx() as repos:  # the app (Telegram reader) runs; worker is down
        await repos.settings.set(heartbeat_key("app"), Heartbeat(at=now).as_dict(), now)
    await h.deliver(h.u.post(h.source(), 31, text="x"))  # stored by the running app
    summary = await run_once(h.rt, trigger="cron", max_seconds=5)
    assert "telegram" not in summary  # never two Telegram readers
    assert summary["worker"]["cycles"] >= 1
    assert len(h.destination()) == 1


async def test_two_workers_never_send_the_same_post_twice(ready: Harness) -> None:
    h = ready
    await h.command(OWNER, "/pause")
    await h.deliver(h.u.post(h.source(), 40, text="یک بار"))
    await h.run()
    async with h.rt.db.tx() as repos:  # unpaused without running the worker
        await repos.settings.set("publish.paused", False, h.clock.now())
    # the same publish executed twice (two workers, a duplicated job …): one message only
    post = await h.post(SOURCE_ID, 40)
    first = await h.rt.publisher.publish(post.id, post.content_version)
    async with h.rt.db.tx() as repos:  # pretend the status update was lost
        row = await repos.posts.get(post.id)
        assert row is not None
        row.processing_status = "approved"
    second = await h.rt.publisher.publish(post.id, post.content_version)
    assert first == "published" and second == "published"
    assert len(h.destination()) == 1


async def test_without_a_token_nothing_is_sent_and_nothing_is_lost(db, cfg) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import make_harness

    h = make_harness(db, cfg, with_api=False)
    await h.rt.start()
    assert h.rt.poller is None
    summary = await run_once(h.rt, trigger="manual", max_seconds=1)
    assert summary["telegram"] == "no_bot_token" and summary["status"] == "ok"
    assert isinstance(h.tg, FakeTelegram) and h.tg.calls == []
