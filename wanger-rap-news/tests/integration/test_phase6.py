"""Phase 6 end to end (docs/DECISIONS.md D-47 … D-50): routed channels (a copy of published news
with the routed channel's own CTA; rules by scene, category, breaking news and importance; never
twice; a rule never reaches back), multilingual copies (an AI text in the channel's language,
post-checked; an admin's ✅ when the news is sensitive or was reviewed; never the source's text
in another language), copies following their news (withdrawal, an admin's edit, a note), the
web dashboard and the mother bot's events. FakeTelegram, FakeAIProvider and the fake clock — no
network, no real AI. Every test runs on SQLite and, when configured, on PostgreSQL."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from tests.conftest import (
    DEST_ID,
    OWNER,
    SOURCE_ID,
    STRANGER,
    Harness,
    make_harness,
    make_settings,
)
from tests.integration.test_intelligence import rows
from tests.integration.test_phase5 import correct, published
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.provider import RewriteOutput
from wanger_rapnews.api.app import create_app
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Channel, Route, RouteCopy, Summary, TelegramPost
from wanger_rapnews.storage.repositories import short_id

ROUTE_FA = -1008888888888  # @rap_release: a Persian routed channel
ROUTE_RU = -1009999999999  # @rus_route: a Russian routed channel (translated copies)
ALBUM = "آلبوم تازهٔ یک رپر ایرانی امروز منتشر شد"
CONCERT = "کنسرت رپ فارسی ماه آینده در تهران برگزار می‌شود"
RU_HEADLINE = "Новый альбом"
RU_TEXT = "Новый альбом иранского рэпера вышел сегодня"


@pytest.fixture
async def fake() -> FakeAIProvider:
    return FakeAIProvider()


@pytest.fixture
async def hr(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """``ready`` (the Persian source and main channel) with AI, plus two channels in Telegram
    that are not registered yet: @rap_release (Persian) and @rus_route (Russian)."""
    h = make_harness(db, cfg, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(ROUTE_FA, "rap_release", "Rap Releases")
    h.tg.add_channel(ROUTE_RU, "rus_route", "Русский рэп")
    yield h
    await h.rt.close()


async def tick(h: Harness) -> Any:
    """One scheduler tick (its ``routes`` step), then the worker."""
    out = await h.rt.scheduler.tick()
    await h.run()
    return out.get("routes")


async def copies(h: Harness) -> list[RouteCopy]:
    return [c for c in await rows(h, RouteCopy)]


async def route_of(h: Harness, chat_id: int) -> tuple[Channel, Route]:
    async with h.rt.db.tx() as repos:
        channel = await repos.channels.by_chat_id(chat_id)
        assert channel is not None
        route = await repos.routes.for_channel(channel.id)
    assert route is not None
    return channel, route


def html(messages: list[dict[str, Any]]) -> list[str]:
    return [str(m.get("html") or m.get("text") or "") for m in messages]


def said(replies: list[str], *needles: str) -> bool:
    return any(all(n in r for n in needles) for r in replies)


# ------------------------------------------------------------------ routed channels (D-47)


async def test_a_routed_channel_gets_a_copy_with_its_own_cta_once(hr: Harness) -> None:
    h = hr
    replies = await h.command(OWNER, "/route add @rap_release")
    assert said(replies, "✅", "@rap_release", "فارسی"), replies
    channel, route = await route_of(h, ROUTE_FA)
    # a destination row that is not the main channel of its language (D-47)
    assert channel.role == "destination" and channel.active is False
    assert route.scenes == ["fa"] and route.categories is None and route.active

    post = await published(h, 10, ALBUM)
    assert len(h.destination()) == 1  # the main channel, as before
    assert h.tg.sent(ROUTE_FA) == []  # copies are the scheduler's
    out = await tick(h)
    assert out["matched"] == 1 and out["sent"] == 1, out
    (copy_msg,) = h.tg.sent(ROUTE_FA)
    (main_msg,) = h.destination()
    assert ALBUM in copy_msg["text"] and "@rap_source" in copy_msg["text"]  # attribution
    assert "rap_release" in str(copy_msg.get("html")) and "rap_dest" not in str(copy_msg["html"])
    assert "rap_dest" in str(main_msg.get("html"))
    (copy,) = await copies(h)
    assert copy.status == "sent" and copy.telegram_post_id == post.id and not copy.translated
    assert copy.reason == "all"

    # never twice (golden rule 6): more ticks, a second /route add
    await tick(h)
    await h.command(OWNER, "/route add @rap_release")
    await tick(h)
    assert len(h.tg.sent(ROUTE_FA)) == 1 and len(await copies(h)) == 1

    # the main channel's own item is never copied to itself; the bot's sources stay sources
    replies = await h.command(OWNER, "/addsourcechannel @rap_release")
    assert said(replies, "⛔️"), replies
    replies = await h.command(OWNER, "/route add @rap_source")
    assert said(replies, "⛔️", "منبع"), replies


async def test_a_routed_channels_posts_are_never_news(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    await h.deliver(h.u.post(h.tg.chats[ROUTE_FA], 50, text=ALBUM))
    await h.run()
    async with h.rt.db.tx() as repos:
        post = await repos.posts.by_message(ROUTE_FA, 50)
    assert post is None or post.processing_status == "ignored_loop"
    assert h.destination() == []


async def test_rules_never_reach_back_and_any_condition_is_enough(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    replies = await h.command(OWNER, "/route @rap_release categories album")
    assert said(replies, "✅", "دسته‌ها"), replies
    await published(h, 10, ALBUM)
    await published(h, 11, CONCERT)
    await tick(h)
    assert [c.reason for c in await copies(h)] == ["category:album"]
    assert len(h.tg.sent(ROUTE_FA)) == 1

    # a wider rule from now on: the concert published before it is not copied
    h.clock.current += timedelta(minutes=1)
    replies = await h.command(OWNER, "/route @rap_release categories all")
    assert said(replies, "همهٔ خبرهای"), replies
    await tick(h)
    assert len(h.tg.sent(ROUTE_FA)) == 1
    h.clock.current += timedelta(minutes=1)
    await published(h, 12, CONCERT + " دوباره")
    await tick(h)
    assert len(h.tg.sent(ROUTE_FA)) == 2

    # off: nothing new; bad input is refused in Persian
    h.clock.current += timedelta(minutes=1)
    replies = await h.command(OWNER, "/route @rap_release off")
    assert said(replies, "⏸"), replies
    h.clock.current += timedelta(minutes=1)
    await published(h, 13, ALBUM + " دوم")
    await tick(h)
    assert len(h.tg.sent(ROUTE_FA)) == 2
    for bad, needle in (
        ("/route @rap_release categories albumz", "دستهٔ ناشناخته"),
        ("/route @rap_release importance 200", "۰ تا ۱۰۰"),
        ("/route @rap_release scenes de", "زبان ناشناخته"),
        ("/route @rap_release breaking maybe", "on یا off"),
        ("/route @nobody_here", "کانال مسیر نیست"),
    ):
        replies = await h.command(OWNER, bad)
        assert said(replies, needle), (bad, replies)
    replies = await h.command(OWNER, "/routes")
    assert said(replies, "🔀", "@rap_release", "فرستاده"), replies
    assert said(await h.command(STRANGER, "/routes"), ACCESS_DENIED)


# ------------------------------------------------------------------ multilingual copies (D-48)


async def test_a_translated_copy_is_an_ai_text_in_the_channels_language(
    hr: Harness, fake: FakeAIProvider
) -> None:
    h = hr
    replies = await h.command(OWNER, "/route add @rus_route ru")
    assert said(replies, "✅", "روسی"), replies
    replies = await h.command(OWNER, "/route @rus_route scenes fa")
    assert said(replies, "✅"), replies
    fake.outputs["rewrite"] = RewriteOutput(headline=RU_HEADLINE, text=RU_TEXT)
    post = await published(h, 10, ALBUM)
    before = len(fake.calls)
    await tick(h)
    (msg,) = h.tg.sent(ROUTE_RU)
    text = str(msg.get("text"))
    assert RU_TEXT in text and RU_HEADLINE in text
    assert ALBUM not in text  # never the source's text in another language
    assert "@rap_source" in text  # attribution (golden rule 4)
    operations = [op for op, _ in fake.calls[before:]]
    assert "rewrite" in operations or "summarize" in operations
    assert "verify" not in operations and "classify" not in operations  # analyse=False
    (copy,) = await copies(h)
    assert copy.translated and copy.status == "sent" and copy.language == "ru"
    assert copy.text is not None and copy.text["text"] == RU_TEXT
    summaries = [s for s in await rows(h, Summary) if s.telegram_post_id == post.id]
    assert any(s.language == "ru" for s in summaries)  # every AI text is kept (D-24)


async def test_without_ai_a_translated_copy_waits_then_is_skipped(
    hr: Harness, fake: FakeAIProvider
) -> None:
    h = hr
    await h.command(OWNER, "/route add @rus_route ru")
    await h.command(OWNER, "/route @rus_route scenes fa")
    await published(h, 10, ALBUM)
    await h.command(OWNER, "/settings ai off")
    attempts = h.rt.cfg.pipeline.routing.max_attempts
    for _ in range(attempts + 1):
        await tick(h)
        h.clock.current += timedelta(minutes=h.rt.cfg.pipeline.routing.retry_minutes + 1)
    assert h.tg.sent(ROUTE_RU) == []
    (copy,) = await copies(h)
    assert copy.status == "skipped" and copy.reason == "ai_off", (copy.status, copy.reason)


async def test_a_reviewed_news_translation_waits_for_an_admins_ok(
    hr: Harness, fake: FakeAIProvider
) -> None:
    h = hr
    await h.command(OWNER, "/route add @rus_route ru")
    await h.command(OWNER, "/route @rus_route scenes fa")
    fake.outputs["rewrite"] = RewriteOutput(headline=RU_HEADLINE, text=RU_TEXT)
    await h.deliver(h.u.post(h.source(), 10, text="جنجال تازه میان دو رپر بعد از یک مصاحبه"))
    await h.run()
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "pending_review"
    await h.command(OWNER, f"/approve {short_id(post.id)}")
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "published"
    before = len(h.tg.sent(OWNER))
    await tick(h)
    assert h.tg.sent(ROUTE_RU) == []
    cards = [m for m in h.tg.sent(OWNER)[before:] if "🌐" in str(m.get("text"))]
    assert len(cards) == 1, h.tg.sent(OWNER)[before:]
    card = cards[0]
    assert RU_TEXT in card["text"] and "بازبینی" in card["text"]
    (copy,) = await copies(h)
    assert copy.status == "review"
    buttons = card["reply_markup"]["inline_keyboard"][0]
    assert buttons[0]["callback_data"] == f"rc:a:{copy.id}"
    replies = await h.click(OWNER, f"rc:a:{copy.id}", card)
    assert said(replies, "✅"), replies
    await tick(h)
    (msg,) = h.tg.sent(ROUTE_RU)
    assert RU_TEXT in str(msg.get("text"))
    (copy,) = await copies(h)
    assert copy.status == "sent" and copy.decided_by == OWNER
    # a second press is harmless
    replies = await h.click(OWNER, f"rc:a:{copy.id}", card)
    assert said(replies, "منتظر تصمیم نیست"), replies


# ------------------------------------------------------------------ copies follow their news


async def test_a_withdrawn_news_takes_its_copies_with_it(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    post = await published(h, 10, ALBUM)
    await tick(h)
    (copy_msg,) = h.tg.sent(ROUTE_FA)
    replies = await correct(h, f"{short_id(post.id)} delete")
    assert said(replies, "🗑"), replies
    await tick(h)
    assert (ROUTE_FA, copy_msg["message_id"]) in h.tg.deleted, h.tg.deleted
    (copy,) = await copies(h)
    assert copy.status == "withdrawn" and copy.withdrawn_at is not None


async def test_a_copy_older_than_48_hours_gets_a_withdrawal_note(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    post = await published(h, 10, ALBUM)
    await tick(h)
    h.clock.current += timedelta(hours=49)
    await correct(h, f"{short_id(post.id)} delete")
    await tick(h)
    notes = h.tg.sent(ROUTE_FA)[1:]
    assert len(notes) == 1 and "⚠️" in str(notes[0].get("text")), h.tg.sent(ROUTE_FA)
    assert notes[0].get("reply_to") == h.tg.sent(ROUTE_FA)[0]["message_id"]
    assert "@rap_source" in str(notes[0].get("text"))  # attribution under it too
    (copy,) = await copies(h)
    assert copy.status == "withdrawn"


async def test_an_admins_edit_and_note_reach_the_copy(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    post = await published(h, 10, ALBUM)
    await tick(h)
    (copy_msg,) = h.tg.sent(ROUTE_FA)
    fixed = "آلبوم تازهٔ یک رپر ایرانی فردا منتشر می‌شود"
    replies = await correct(h, f"{short_id(post.id)} edit {fixed}")
    assert said(replies, "✏️") or said(replies, "✅"), replies
    await tick(h)
    (shown,) = h.tg.sent(ROUTE_FA)  # the same message, edited: nothing new in the channel
    assert shown["message_id"] == copy_msg["message_id"] and shown.get("edited")
    assert fixed in str(shown.get("text")), shown
    note = "تاریخ انتشار آلبوم اصلاح شد"
    await correct(h, f"{short_id(post.id)} {note}")
    await tick(h)
    notes = [m for m in h.tg.sent(ROUTE_FA)[1:] if note in str(m.get("text"))]
    assert len(notes) == 1 and notes[0].get("reply_to") == copy_msg["message_id"]
    await tick(h)  # never twice
    assert len([m for m in h.tg.sent(ROUTE_FA) if note in str(m.get("text"))]) == 1


async def test_a_post_waiting_for_a_human_is_never_copied_meanwhile(hr: Harness) -> None:
    h = hr
    await h.command(OWNER, "/route add @rap_release")
    await published(h, 10, ALBUM)
    async with h.rt.db.tx() as repos:
        await repos.session.execute(
            sa.update(TelegramPost)
            .where(TelegramPost.source_message_id == 10)
            .values(pending_edit={"version": 2, "reasons": ["sensitive:death"]})
        )
    await tick(h)
    assert h.tg.sent(ROUTE_FA) == []
    (copy,) = await copies(h)
    assert copy.status == "pending"


async def test_the_main_channel_is_not_given_its_own_news(hr: Harness) -> None:
    h = hr
    replies = await h.command(OWNER, "/route add @rap_dest")
    assert said(replies, "✅", "کانال اصلی"), replies
    channel, route = await route_of(h, DEST_ID)
    assert channel.active and route.breaking and "fa" not in route.scenes
    await h.command(OWNER, "/route @rap_dest scenes fa")
    await published(h, 10, ALBUM)
    await tick(h)
    assert len(h.destination()) == 1 and await copies(h) == []


# ------------------------------------------------------------------ the web dashboard (D-49)

DASH_TOKEN = "dash-Token_for-tests-0123456789abcdefXYZ"
DASH_PAGES = ("", "/news", "/review", "/events", "/sources", "/corrections", "/routes")


def dashboard_client(h: Harness) -> httpx.AsyncClient:
    app = create_app(stats=h.rt.stats, dashboard=h.rt.dashboard)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://bot")


@pytest.fixture
async def hd(db: Database, cfg: AppConfig, fake: FakeAIProvider) -> AsyncIterator[Harness]:
    """``hr`` with the dashboard on (its token set)."""
    settings = make_settings(dashboard_token=DASH_TOKEN, webhook_secret="x" * 20)
    h = make_harness(db, cfg, settings=settings, ai=fake)
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(ROUTE_FA, "rap_release", "Rap Releases")
    yield h
    await h.rt.close()


async def login(client: httpx.AsyncClient, token: str = DASH_TOKEN) -> httpx.Response:
    return await client.post("/dashboard/login", data={"token": token})


async def test_without_a_token_there_is_no_dashboard(hr: Harness) -> None:
    assert hr.rt.dashboard is None
    async with dashboard_client(hr) as client:
        for path in ("/dashboard", "/dashboard/login", "/dashboard/news"):
            assert (await client.get(path)).status_code == 404
        assert (await login(client)).status_code == 404
    # a short token is refused by doctor / validate-config, and no dashboard is built
    weak = make_settings(dashboard_token="short")
    assert weak.dashboard_problems() and not weak.dashboard_enabled


async def test_the_dashboard_needs_the_token_and_a_signed_cookie(hd: Harness) -> None:
    h = hd
    async with dashboard_client(h) as client:
        for page in DASH_PAGES:
            response = await client.get(f"/dashboard{page}")
            assert response.status_code == 303, page
            assert response.headers["location"] == "/dashboard/login"
        page = await client.get("/dashboard/login")
        assert page.status_code == 200 and 'dir="rtl"' in page.text and "توکن" in page.text
        wrong = await login(client, "x" * 40)
        assert wrong.status_code == 401 and "توکن درست نیست" in wrong.text
        assert "set-cookie" not in wrong.headers
        # a forged or stale cookie is no session
        client.cookies.set("wr_dash", "9999999999." + "0" * 64, domain="bot", path="/dashboard")
        assert (await client.get("/dashboard")).status_code == 303
        client.cookies.clear()
        good = await login(client)
        assert good.status_code == 303 and good.headers["location"] == "/dashboard"
        cookie = good.headers["set-cookie"]
        for flag in ("wr_dash=", "HttpOnly", "Secure", "SameSite=strict", "Path=/dashboard"):
            assert flag.lower() in cookie.lower(), cookie
        assert DASH_TOKEN not in cookie  # the cookie carries a signature, never the token
        for page in DASH_PAGES:
            response = await client.get(f"/dashboard{page}")
            assert response.status_code == 200, (page, response.text[:300])
            assert 'lang="fa" dir="rtl"' in response.text
        # the session ends with its time
        h.clock.current += timedelta(hours=h.rt.cfg.pipeline.dashboard.session_hours, seconds=1)
        assert (await client.get("/dashboard")).status_code == 303
        await login(client)
        out = await client.post("/dashboard/logout")
        assert out.status_code == 303 and "wr_dash=" in out.headers["set-cookie"]


async def test_every_dashboard_response_has_the_security_headers(hd: Harness) -> None:
    async with dashboard_client(hd) as client:
        responses = [await client.get("/dashboard/login"), await login(client)]
        responses += [await client.get(f"/dashboard{page}") for page in DASH_PAGES]
        responses.append(await client.get("/dashboard/dashboard.css"))
    for response in responses:
        csp = response.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "script-src" not in csp
        assert "frame-ancestors 'none'" in csp and "form-action 'self'" in csp
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
    assert responses[-1].headers["content-type"].startswith("text/css")
    for response in responses[:-1]:
        assert "<script" not in response.text.lower()


async def test_failed_logins_lock_the_address_out(hd: Harness) -> None:
    h = hd
    tries = h.rt.cfg.pipeline.dashboard.max_failures
    async with dashboard_client(h) as client:
        for _ in range(tries):
            assert (await login(client, "y" * 40)).status_code == 401
        locked = await login(client)  # even the right token waits now
        assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
        assert "set-cookie" not in locked.headers
        h.clock.current += timedelta(minutes=h.rt.cfg.pipeline.dashboard.lockout_minutes + 1)
        assert (await login(client)).status_code == 303
        # a cross-site form post is refused; an oversized one is not a login
        refused = await client.post(
            "/dashboard/login", data={"token": DASH_TOKEN}, headers={"sec-fetch-site": "cross-site"}
        )
        assert refused.status_code == 403
        big = await client.post("/dashboard/login", data={"token": DASH_TOKEN, "x": "z" * 5000})
        assert big.status_code == 401


async def test_the_dashboard_shows_the_news_escaped_and_no_secret(hd: Harness) -> None:
    h = hd
    await h.command(OWNER, "/route add @rap_release")
    nasty = ALBUM + ' <script>alert("x")</script> <img src=x onerror=alert(1)>'
    post = await published(h, 10, nasty)
    await tick(h)
    async with dashboard_client(h) as client:
        await login(client)
        news = await client.get("/dashboard/news")
        pages = [news] + [await client.get(f"/dashboard{page}") for page in DASH_PAGES]
        filtered = await client.get("/dashboard/news?scene=ru")
        bogus = await client.get('/dashboard/news?scene="><script>')
    assert ALBUM in news.text and short_id(post.id) in news.text
    assert "<script>" not in news.text and "&lt;script&gt;" in news.text
    assert "<img" not in news.text
    assert "https://t.me/rap_dest/" in news.text  # the main message, a public channel
    assert ALBUM not in filtered.text and bogus.status_code == 200
    routes = pages[DASH_PAGES.index("/routes") + 1]
    assert "@rap_release" in routes.text and "فرستاده" in routes.text
    secrets = [s for s in h.rt.settings.secrets() if s] + [DASH_TOKEN]
    for page in pages:
        for secret in secrets:
            assert secret not in page.text


# ------------------------------------------------------------------ the mother bot (D-50)

MOTHER_URL = "https://mother.example/wanger/events"
MOTHER_SECRET = "mother-secret-for-tests-0123456789-abcdef"


class Mother:
    """A fake mother bot behind ``httpx.MockTransport``: keeps each request, answers ``status``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def events(self, index: int = -1) -> list[dict[str, Any]]:
        body = json.loads(self.requests[index].content)
        assert body["bot"] == "wanger-rap-news" and body["version"] == 1
        return list(body["events"])


@pytest.fixture
async def mother() -> Mother:
    return Mother()


@pytest.fixture
async def hm(
    db: Database, cfg: AppConfig, fake: FakeAIProvider, mother: Mother
) -> AsyncIterator[Harness]:
    settings = make_settings(mother_url=MOTHER_URL, mother_secret=MOTHER_SECRET)
    h = make_harness(db, cfg, settings=settings, ai=fake, mother_http=mother.client())
    await h.rt.start()
    await h.setup_channels()
    h.tg.add_channel(ROUTE_FA, "rap_release", "Rap Releases")
    yield h
    await h.rt.close()


async def feed(h: Harness, *, settle: bool = True) -> Any:
    if settle:
        h.clock.current += timedelta(seconds=h.rt.cfg.pipeline.mother.settle_seconds + 1)
    assert h.rt.mother is not None
    return await h.rt.mother.tick()


async def test_the_mother_bot_gets_signed_events_of_what_was_published(
    hm: Harness, mother: Mother
) -> None:
    h = hm
    assert await feed(h, settle=False) == {"started": True}  # from now on: no history
    await h.command(OWNER, "/route add @rap_release")
    post = await published(h, 10, ALBUM)
    await tick(h)  # the copy (the scheduler's own mother step sees nothing settled yet)
    assert mother.requests == []
    out = await feed(h)
    assert out["events"] == 2 and out["ok"], out
    (request,) = mother.requests
    assert str(request.url) == MOTHER_URL and request.method == "POST"
    stamp = request.headers["x-wanger-timestamp"]
    expected = hmac.new(
        MOTHER_SECRET.encode(), stamp.encode() + b"." + request.content, hashlib.sha256
    ).hexdigest()
    assert request.headers["x-wanger-signature"] == f"sha256={expected}"
    events = {e["type"]: e for e in mother.events()}
    assert set(events) == {"news.published", "news.copied"}
    main = events["news.published"]
    assert main["channel"]["username"] == "rap_dest" and ALBUM in main["text"]
    assert main["link"].startswith("https://t.me/rap_dest/")
    assert main["item"]["kind"] == "post" and main["item"]["id"] == str(post.id)
    assert main["item"]["source"]["channel"] == "@rap_source"
    assert events["news.copied"]["channel"]["username"] == "rap_release"
    body = request.content.decode()
    for secret in [s for s in h.rt.settings.secrets() if s]:
        assert secret not in body

    # the cursor moved: nothing twice; then a note reaches the mother bot too
    assert (await feed(h))["events"] == 0 and len(mother.requests) == 1
    await correct(h, f"{short_id(post.id)} تاریخ انتشار آلبوم اصلاح شد")
    out = await feed(h)
    (fix,) = [e for e in mother.events() if e["type"] == "news.corrected"]
    assert fix["correction"]["kind"] == "note" and "تاریخ انتشار" in fix["text"]


async def test_a_refused_delivery_waits_and_comes_again_with_the_same_ids(
    hm: Harness, mother: Mother
) -> None:
    h = hm
    await feed(h, settle=False)
    await published(h, 10, ALBUM)
    mother.status = 503
    assert (await feed(h))["ok"] is False
    first = [e["id"] for e in mother.events()]
    assert await feed(h, settle=False) == "backoff"  # waits backoff_seconds
    backoff = h.rt.cfg.pipeline.mother.backoff_seconds
    h.clock.current += timedelta(seconds=backoff + 1)
    assert (await feed(h, settle=False))["ok"] is False
    h.clock.current += timedelta(seconds=2 * backoff + 1)  # doubled
    assert await feed(h, settle=False) != "backoff"
    notices = [m for m in h.tg.sent(OWNER) if "بات مادر" in str(m.get("text"))]
    assert len(notices) == 1  # once, at the third failure in a row
    mother.status = 200
    h.clock.current += timedelta(seconds=4 * backoff + 1)
    assert (await feed(h, settle=False))["ok"] is True
    assert [e["id"] for e in mother.events()] == first  # at least once, the same ids
    assert (await feed(h))["events"] == 0


async def test_without_the_mother_settings_nothing_is_sent(hr: Harness) -> None:
    assert hr.rt.mother is not None and await hr.rt.mother.tick() == "off"
    for values in (
        {"mother_url": "http://mother.example/x", "mother_secret": MOTHER_SECRET},
        {"mother_url": MOTHER_URL, "mother_secret": "short"},
        {"mother_url": MOTHER_URL},
        {"mother_secret": MOTHER_SECRET},
    ):
        settings = make_settings(**values)
        assert settings.mother_problems() and not settings.mother_enabled, values
    ok = make_settings(mother_url=MOTHER_URL, mother_secret=MOTHER_SECRET)
    assert not ok.mother_problems() and ok.mother_enabled
    assert MOTHER_SECRET in ok.secrets() and MOTHER_URL in ok.secrets()  # redacted in logs
