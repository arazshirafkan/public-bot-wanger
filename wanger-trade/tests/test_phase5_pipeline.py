"""Breaking news, digests, rules, trends, settings, clean-up and the mother bot, end to end."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr, ValidationError

from wanger_trade.adapters.http.ssrf import UrlGuard
from wanger_trade.adapters.mother import MotherWebhook
from wanger_trade.config.models import RuleConfig, RulesFile
from wanger_trade.db.tables import AIRun, Article, PublishedPost, SystemLog, TelegramUpdate
from wanger_trade.domain.enums import PublishMode
from wanger_trade.services import mother
from wanger_trade.settings import Settings

from .conftest import (
    NOW,
    OWNER_ID,
    PUBLIC_IP,
    TEST_CHANNEL,
    WIRE_URL,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    StaticResolver,
    first_feeds,
    make_config,
    not_sent,
    rss,
    uncertain,
)
from .fake_ai import FakeAI
from .test_editions import ENGLISH, MACRO_CHAT, RETAIL, RETAIL_FA, to, with_channels
from .test_phase2_pipeline import HACK, STRANGER, ai, by_title, callback, card, message, posts, step

BIG = {"significance": 10, "market_impact": 10, "international_scope": 10, "surprise": 10}
FED = "Fed cuts interest rates by 25 basis points"
FED_FA = {
    "title": "فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد",
    "summary": "فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد.",
}


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    fake = FakeAI(translations={"English": ENGLISH})
    fake.drafts[RETAIL] = {**RETAIL_FA, "importance": BIG}
    fake.drafts[FED] = {**FED_FA, "importance": BIG}
    async with server.client() as http:
        harness = Harness(
            engine=engine,
            config=make_config(),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=fake,
            owner_id=OWNER_ID,
            admin_ids=frozenset({OWNER_ID}),
        )
        await harness.run()
        yield harness


def news(h: Harness, *titles: str, age: float = 0) -> None:
    """These headlines arrive in 15 minutes, ``age`` minutes old by then."""
    when = h.clock.now() + timedelta(minutes=15 - age)
    items = [
        {
            "title": t,
            "link": f"https://wire.example/p5/{hashlib.md5(t.encode()).hexdigest()}",
            "when": when,
        }
        for t in titles
    ]
    h.server.add(WIRE_URL, rss(items))


def update(h: Harness, text: str) -> None:
    h.telegram.updates.append(message(len(h.telegram.updates) + 1, text))


async def ask(h: Harness, text: str) -> str:
    """What the bot answers the owner."""
    update(h, text)
    before = len(h.telegram.sent())
    h.clock.advance(minutes=1)
    await h.run()
    return next(p["text"] for p in h.telegram.sent()[before:] if p["chat_id"] == OWNER_ID)


# ------------------------------------------------------------------ breaking


async def test_fresh_important_news_goes_out_as_breaking(h: Harness) -> None:
    news(h, FED, age=5)
    await step(h)
    (post,) = posts(h)
    assert post.startswith("🚨 فوری\n\n") and post.endswith("توصیهٔ مالی.")
    row = (await by_title(h))[FED]
    assert row.scores is not None and row.scores["breaking"] == "event:rate_decision"
    assert row.scores["breaking_sent"]


async def test_old_or_undated_or_small_news_is_not_breaking(h: Harness) -> None:
    ai(h).drafts[RETAIL] = RETAIL_FA  # ordinary scores
    news(h, FED, RETAIL, age=45)
    await step(h)
    assert len(posts(h)) == 2 and not any("🚨" in p for p in posts(h))


async def test_the_hourly_cap(h: Harness) -> None:
    update(h, "/settings breaking_per_hour 1")
    news(h, FED, RETAIL, age=1)
    summary_posts_before = len(posts(h))
    await step(h)
    sent = posts(h)[summary_posts_before:]
    assert len(sent) == 2 and sum(p.startswith("🚨 فوری") for p in sent) == 1
    assert sent[0].startswith("🚨")  # candidates first


async def test_breaking_never_skips_the_owner(h: Harness) -> None:
    ai(h).drafts[HACK] = {
        "title": "هک صرافی نمونه",
        "summary": "۴۰ میلیون دلار سرقت شد.",
        "importance": BIG,
    }
    news(h, HACK, age=1)
    await step(h)
    row = (await by_title(h))[HACK]
    assert row.status == "pending_review" and posts(h) == []
    assert "🚨 نامزد خبر فوری" in card(h, row.id)["text"]
    h.telegram.updates.append(callback(1, f"rv:a:{row.id}"))
    await step(h, 5)
    assert posts(h)[0].startswith("🚨 فوری")


async def test_an_extra_channel_says_breaking_in_its_language(h: Harness) -> None:
    h.config = with_channels(make_config(), "en", "fa-macro")
    en = type(TEST_CHANNEL).parse("-100777")
    h.edition_chats = {"en": en, "fa-macro": MACRO_CHAT}
    h.mode, h.chat = PublishMode.MAIN, type(TEST_CHANNEL).parse("-100888")
    news(h, RETAIL, age=1)
    ai(h).drafts[RETAIL] = {**RETAIL_FA, "importance": BIG}
    await step(h)
    assert to(h, h.chat)[0]["text"].startswith("🚨 فوری")
    assert to(h, MACRO_CHAT)[0]["text"].startswith("🚨 فوری")
    assert to(h, en)[0]["text"].startswith("🚨 BREAKING\n\n")


# ------------------------------------------------------------------ rules


def with_rule(h: Harness, when: str, **then: Any) -> None:
    file = RulesFile(rules=[RuleConfig(name="mine", when=when, then=then)])
    h.config = h.config.model_copy(update={"rules": file})


async def test_a_rule_can_ask_for_the_owner(h: Harness) -> None:
    with_rule(h, "market == macro", human_review=True, breaking=False)
    news(h, RETAIL, age=1)
    await step(h)
    row = (await by_title(h))[RETAIL]
    assert (row.status, row.review_reason) == ("pending_review", "rule:mine")
    text = card(h, row.id)["text"]
    assert "قاعدهٔ سردبیری شما: mine" in text and "📏" in text and "🚨" not in text
    assert "market == macro" in await ask(h, "/rules")


async def test_a_rule_cannot_publish_a_sensitive_item(h: Harness) -> None:
    with_rule(h, "importance >= 0", priority="critical", breaking=True)
    news(h, HACK, age=1)
    await step(h)
    row = (await by_title(h))[HACK]
    assert row.status == "pending_review" and (row.review_reason or "").startswith("sensitive:")
    assert posts(h) == []


# ------------------------------------------------------------------ settings, sources, reports


async def test_settings_apply_in_the_same_run(h: Harness) -> None:
    update(h, "/settings mode semi")
    news(h, RETAIL, age=1)
    await step(h)
    assert (await by_title(h))[RETAIL].review_reason == "semi_auto"
    assert "semi</b> (فایل: auto)" in await ask(h, "/settings")
    assert "نادرست" in await ask(h, "/settings min_confidence 20")
    assert "نیست" in await ask(h, "/settings guard off")
    assert "برگشت" in await ask(h, "/settings reset")
    news(h, FED, age=1)
    await step(h)
    assert len(posts(h)) == 1


async def test_a_source_can_be_switched_off_and_on(h: Harness) -> None:
    assert "خاموش شد" in await ask(h, "/sources off test-wire")
    asked = len([r for r in h.server.requests if str(r.url) == WIRE_URL])
    news(h, RETAIL)
    await step(h)
    assert len([r for r in h.server.requests if str(r.url) == WIRE_URL]) == asked
    assert "⭕ Example Wire" in await ask(h, "/sources")
    assert "نیست" in await ask(h, "/sources off nobody")
    assert "روشن شد" in await ask(h, "/sources on test-wire")
    assert len(posts(h)) == 1  # read again in the same run


async def test_reports(h: Harness) -> None:
    news(h, RETAIL, FED)
    await step(h)
    stats = await ask(h, "/stats")
    assert "پست خبری: ۲" in stats and "اقتصاد کلان" in stats and "Example Wire" in stats
    usage = await ask(h, "/ai")
    assert "summarize: " in usage and "verify: " in usage
    assert "کانال تست" in await ask(h, "/channel")
    assert "۲۴ ساعت سابقه" in await ask(h, "/trending")
    assert "سرور همیشه‌روشن ندارد" in await ask(h, "/status")
    for name in ("stats", "ai", "settings", "rules", "trending"):  # the panel's buttons
        h.telegram.updates.append(callback(len(h.telegram.updates) + 1, f"pn:{name}"))
    before = len(h.telegram.sent())
    await step(h)
    assert len(h.telegram.sent()) == before + 5
    h.telegram.updates.append(message(len(h.telegram.updates) + 1, "/settings mode semi", STRANGER))
    await step(h)
    assert len(h.telegram.sent()) == before + 5  # no answer, no change
    assert "(فایل" not in await ask(h, "/settings")


# ------------------------------------------------------------------ digests


HEADLINES = {
    RETAIL: RETAIL_FA,
    FED: FED_FA,
    "Gold rises 2% to $4,500 an ounce": {
        "title": "طلا با ۲ درصد افزایش به ۴۵۰۰ دلار رسید",
        "summary": "هر اونس طلا با ۲ درصد افزایش به ۴۵۰۰ دلار رسید.",
    },
}


async def publish_three(h: Harness) -> None:
    for title, draft in HEADLINES.items():
        ai(h).drafts[title] = {**draft, "importance": BIG}
    news(h, *HEADLINES)
    await step(h)
    assert len(posts(h)) == 3


def digests(h: Harness) -> list[str]:
    return [p for p in posts(h) if p.startswith(("🗞", "📆"))]


async def test_the_daily_digest_goes_out_once(h: Harness) -> None:
    await publish_three(h)
    calls = len(ai(h).calls)
    h.clock.current = datetime(2026, 12, 18, 18, 31, tzinfo=UTC)
    assert (await h.run()).digests == {"daily": "sent"}
    (text,) = digests(h)
    assert FED_FA["title"] in text and "https://t.me/" in text and text.endswith("توصیهٔ مالی.")
    assert "۱۵:۴۵" in text  # the time of the news, not of the digest
    assert (await h.run()).digests == {"daily": "already"}
    assert len(digests(h)) == 1 and len(ai(h).calls) == calls
    h.clock.current = datetime(2026, 12, 19, 7, 31, tzinfo=UTC)
    assert (await h.run()).digests == {"weekly": "sent"}
    assert digests(h)[1].startswith("📆") and "جمعه ۱۵:۴۵" in digests(h)[1]


async def test_digest_failures_follow_the_claim_protocol(h: Harness) -> None:
    await publish_three(h)
    h.clock.current = datetime(2026, 12, 18, 18, 31, tzinfo=UTC)
    h.telegram.fail("sendMessage", not_sent(400))
    assert (await h.run()).digests == {"daily": "failed"}
    h.telegram.fail("sendMessage", uncertain())
    assert (await h.run()).digests == {"daily": "uncertain"}
    assert (await h.run()).digests == {"daily": "already"}  # never resent


async def test_no_digest_of_too_little_or_when_paused(h: Harness) -> None:
    news(h, RETAIL)
    await step(h)
    h.clock.current = datetime(2026, 12, 18, 18, 31, tzinfo=UTC)
    assert (await h.run()).digests == {"daily": "too_few"}
    update(h, "/pause")
    assert (await h.run()).digests == {}


async def test_a_dry_run_shows_the_digest(h: Harness) -> None:
    h.mode = PublishMode.DRY_RUN
    for title, draft in HEADLINES.items():
        ai(h).drafts[title] = {**draft, "importance": BIG}
    news(h, *HEADLINES)
    await step(h)
    h.clock.current = datetime(2026, 12, 18, 18, 31, tzinfo=UTC)
    assert (await h.run()).digests == {"daily": "dry_run"}
    assert h.telegram.sent() == [] and any("🗞" in o for o in h.output)


# ------------------------------------------------------------------ trends, clean-up


async def test_a_trend_is_told_once(h: Harness) -> None:
    async def store(n: int, at: datetime, assets: list[str]) -> None:
        async with h.repos() as repos:
            base = (await repos.session.scalars(sa.select(Article).limit(1))).one()
            values = {c.name: getattr(base, c.name) for c in Article.__table__.columns}
            values.update(
                id=None, external_id=f"x{n}", url_key=f"x.example/{n}", effective_at=at, assets=assets, status="published", story_id=None,
                url=f"https://x.example/{n}", canonical_url=f"https://x.example/{n}",
            )  # fmt: skip
            values = {k: f"{v}{n}" if k.endswith("_hash") and v else v for k, v in values.items()}
            repos.session.add(Article(**{k: v for k, v in values.items() if k != "id"}))
            await repos.commit()

    now = h.clock.now()
    await store(1, now - timedelta(hours=60), ["GOLD"])
    for n in range(2, 6):
        await store(n, now - timedelta(minutes=n), ["BTC"])
    h.clock.advance(minutes=16)
    assert (await h.run()).trending == ["asset:BTC"]
    alerts = [p["text"] for p in h.telegram.sent() if p["text"].startswith("📈")]
    assert len(alerts) == 1 and "(BTC): ۴ ماجرا" in alerts[0]
    assert posts(h) == []  # private, never a channel post
    h.clock.advance(minutes=16)
    assert (await h.run()).trending == []
    assert "(BTC)" in await ask(h, "/trending")


async def test_the_daily_clean_up(h: Harness) -> None:
    update(h, "/status")
    news(h, RETAIL)
    await step(h)
    async with h.repos() as repos:
        await repos.session.execute(sa.update(Article).values(content_original="the feed's body"))
        await repos.commit()
    h.clock.advance(minutes=24 * 60 * 31)
    cleaned = (await h.run()).cleaned
    assert all(n > 0 for n in cleaned.values()) and len(cleaned) == 4, cleaned
    assert (await h.run()).cleaned == {}  # once a day
    async with h.repos() as repos:
        s = repos.session
        row = (await s.scalars(sa.select(Article).where(Article.title_original == RETAIL))).one()
        assert row.content_original == "" and row.summary_id is not None
        assert (await s.scalars(sa.select(PublishedPost.text))).all()  # posts stay
        assert set((await s.scalars(sa.select(AIRun.response_excerpt))).all()) == {None}
        assert not (await s.scalars(sa.select(TelegramUpdate))).all()
        oldest = await s.scalar(sa.select(sa.func.min(SystemLog.created_at)))
    assert oldest is not None and oldest > NOW + timedelta(days=1)
    await step(h)
    assert len(posts(h)) == 1  # nothing comes back


# ------------------------------------------------------------------ the mother bot


def webhook(
    handler: Any, ip: Any = PUBLIC_IP, url: str = "https://mother.example/hook"
) -> MotherWebhook:
    return MotherWebhook(
        SecretStr(url),
        SecretStr("s3cret"),
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        UrlGuard(StaticResolver({}, default=ip), [443]),
        clock=lambda: 1_800_000_000.0,
    )


async def test_the_webhook_is_signed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200 if len(seen) == 1 else 302, headers={"location": "https://x"})

    hook = webhook(handler)
    assert await hook.send("run", {"published": 2})
    request = seen[0]
    expected = hmac.new(b"s3cret", b"1800000000." + request.content, hashlib.sha256).hexdigest()
    assert request.headers["x-wanger-signature"] == f"sha256={expected}"
    body = json.loads(request.content)
    assert body["bot"] == "wanger-trade" and body["payload"] == {"published": 2}
    assert not await hook.send("run", {}) and len(seen) == 2  # a redirect is not followed
    assert not await webhook(handler, ip=["10.0.0.5"]).send("run", {}) and len(seen) == 2


def test_mother_settings() -> None:
    with pytest.raises(ValidationError):
        Settings(mother_url=SecretStr("http://mother.example"))
    with pytest.raises(ValidationError):
        Settings(dashboard_token=SecretStr("short"))
    settings = Settings(mother_url=SecretStr("https://m.example/abc"), mother_secret=SecretStr("k"))
    assert {"https://m.example/abc", "k"} <= set(settings.secrets())


async def test_the_mother_bot_hears_only_counts(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[dict[str, Any]] = []
    working = True

    class Sender:
        async def send(self, kind: str, payload: dict[str, Any]) -> bool:
            heard.append(payload)
            return working

    deps = h.deps

    def with_mother() -> Any:
        found = deps()
        found.mother = Sender()
        return found

    monkeypatch.setattr(h, "deps", with_mother)
    await step(h)
    assert heard == []  # nothing happened
    news(h, FED, age=1)
    await step(h)
    assert heard[0]["published"] == 1 and heard[0]["breaking"] == 1
    assert "نرخ" not in json.dumps(heard, ensure_ascii=False)
    working = False
    news(h, RETAIL)
    await step(h)  # a mother bot that is down never hurts a run
    assert len(posts(h)) == 2
    h.mode = PublishMode.DRY_RUN
    news(h, HACK)
    h.clock.advance(minutes=15)
    await h.run()
    assert len(heard) == 2


def test_the_payload_counts() -> None:
    run = {
        "publish": {"sent": 0},
        "digests": {"daily": "already", "weekly": "sent"},
        "editions": {"sent": {"en": 2}},
        "calendar": {"post": "sent"},
    }
    body = mother.payload(run, 4)
    assert body is not None and body["digests"] == ["weekly"] and body["editions"] == 2
    assert body["pending_review"] == 4 and body["calendar"] is True


# ------------------------------------------------------------------ a quiet run is a cheap run


async def test_a_quiet_run_neither_mirrors_the_config_nor_reads_the_news(h: Harness) -> None:
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if statement != "BEGIN":  # SQLite only; not a read or a write
            seen.append(" ".join(statement.split()))

    sa.event.listen(h.engine.sync_engine, "before_cursor_execute", record)
    await step(h)
    assert not any("name_glossary" in s or "INSERT INTO assets" in s for s in seen)
    recent = "SELECT articles.id, articles.simhash"  # the look-alike index, up to 5000 rows
    assert not any(s.startswith(recent) for s in seen)
    assert len(seen) < 60
    news(h, FED)
    await step(h)  # something new: now it is read, once
    assert sum(s.startswith(recent) for s in seen) == 1
    seen.clear()
    assets = h.config.markets.assets
    markets = h.config.markets.model_copy(update={"assets": assets[:-1]})
    h.config = h.config.model_copy(update={"markets": markets})
    await step(h)  # the file changed: mirrored again
    assert sum("INSERT INTO assets" in s for s in seen) == len(assets) - 1
