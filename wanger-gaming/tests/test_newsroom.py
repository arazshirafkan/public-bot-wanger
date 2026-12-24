"""Phase 5: breaking news, quiet hours, digests, trends, rules, statistics, dashboard, mother bot."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from wanger_gaming.adapters.mother import MotherWebhook
from wanger_gaming.api.app import create_app
from wanger_gaming.config.models import (
    AppConfig,
    BreakingConfig,
    EditorialRule,
    TrendsConfig,
)
from wanger_gaming.db.tables import Article, PublishedPost
from wanger_gaming.domain.breaking import is_breaking
from wanger_gaming.domain.enums import EventType, PublishMode
from wanger_gaming.domain.rules import judge
from wanger_gaming.domain.trends import Mention, trends
from wanger_gaming.formatting.post import DigestLine, render_digest
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.pipeline import Pipeline

from .conftest import (
    NOW,
    PUBLIC_IP,
    Harness,
    StaticResolver,
    UrlGuard,
    not_sent,
    real_config,
    uncertain,
)
from .test_multilingual import again, rows, with_languages
from .test_review import ask, channel, private, tap
from .test_stories import A, B, prepare, publish, story

BIG = {"significance": 10, "audience": 10, "rarity": 10}
BODY = "Fable is cancelled, Playground Games has announced."


def pipeline_with(h: Harness, **parts: Any) -> None:
    """``breaking={"max_per_hour": 0}``: changed fields of parts of pipeline.yaml."""
    p = h.config.pipeline
    found = {k: getattr(p, k).model_copy(update=v) for k, v in parts.items()}
    h.config = h.config.model_copy(update={"pipeline": p.model_copy(update=found)})


def editorial_with(h: Harness, **parts: Any) -> None:
    editorial = h.config.editorial.model_copy(update=parts)
    h.config = h.config.model_copy(update={"editorial": editorial})


@pytest.fixture
async def h(harness: Harness) -> Harness:
    await prepare(harness)
    return harness


async def big(h: Harness, title: str = "Fable is cancelled", url: str = A, **extra: Any) -> Article:
    body = extra.pop("body", BODY)
    names = [{"name": "Fable", "kind": "game"}]
    common = {"event_type": "cancellation", "importance": BIG, "platforms": [], "names": names}
    fields = {**common, **extra}
    return await publish(h, url, title, body, **story(title, body, **fields))


# ------------------------------------------------------------------ breaking


def test_what_is_breaking() -> None:
    cfg = BreakingConfig(event_thresholds={EventType.DELAY: 70})

    def check(**changed: Any) -> bool:
        base: dict[str, Any] = {
            "event": EventType.ANNOUNCEMENT, "importance": 82, "age_hours": 1, "rumor": False,
            "leads": True, "last_hour": 0, "last_day": 0,
        }  # fmt: skip
        return is_breaking(cfg, **{**base, **changed})

    assert check()
    assert not check(importance=81) and check(importance=70, event=EventType.DELAY)
    assert not check(rumor=True) and not check(leads=False) and not check(age_hours=3.1)
    assert not check(last_hour=2) and not check(last_day=6)


async def test_a_breaking_post_is_marked_and_loud_at_night(h: Harness) -> None:
    h.clock.current = datetime(2026, 12, 19, 1, 0, tzinfo=UTC)
    small = await publish(h, B, "A tiny studio shows its garden game", "A garden game.")
    found = await big(h)
    assert found.breaking_at is not None and small.breaking_at is None
    quiet, loud = [p for p in h.telegram.sent() if p["chat_id"] < 0]
    assert quiet["disable_notification"] is True and "disable_notification" not in loud
    assert "🚨 <b>Fable is cancelled</b>" in loud["text"] and "🚨" not in quiet["text"]


async def test_breaking_can_be_switched_off_and_is_limited(h: Harness) -> None:
    pipeline_with(h, breaking={"max_per_hour": 1})
    assert (await big(h)).breaking_at is not None
    other = await big(h, "Halo is cancelled", B, body="Halo is cancelled, Halo Studios has announced.", names=[{"name": "Halo", "kind": "game"}])  # fmt: skip
    assert other.status == "published" and other.breaking_at is None
    assert "off" in await ask(h, "/settings breaking off")
    h.clock.advance(hours=2)
    third = await big(h, "Doom is cancelled", body="Doom is cancelled, id Software has announced.", names=[{"name": "Doom", "kind": "game"}])  # fmt: skip
    assert third.status == "published" and third.breaking_at is None


async def test_a_sensitive_item_is_breaking_only_after_the_approval(h: Harness) -> None:
    found = await big(h, accusation=True)
    assert found.status == "pending_review" and found.breaking_at is None and channel(h) == []
    tap(h, f"rv:a:{found.id}")
    await again(h, minutes=1)
    assert "🚨" in channel(h)[0]


async def test_an_approved_rumour_is_never_breaking(h: Harness) -> None:
    title = "Fable may be cancelled, insider claims"
    found = await big(h, title, body="Fable may be cancelled, an insider claims.", rumor=True)
    assert found.status == "pending_review"
    tap(h, f"rv:a:{found.id}")
    await again(h, minutes=1)
    assert "🕵️" in channel(h)[0] and "🚨" not in channel(h)[0]


# ------------------------------------------------------------------ the owner's rules


def rule(**fields: Any) -> EditorialRule:
    return EditorialRule.model_validate({"id": "mine", **fields})


def test_conditions_of_a_rule() -> None:
    facts: dict[str, Any] = {
        "event": EventType.UPDATE_PATCH, "source": "ign", "franchises": ["halo"], "publishers": [],
        "text": "Halo Mobile gets a patch",
    }  # fmt: skip
    both = rule(when={"events": ["update_patch"], "words": ["mobile"]}, action="skip")
    assert judge([both], **facts).action == "skip"
    assert judge([both], **{**facts, "text": "Halo automobile patch"}).action is None
    assert judge([both], **{**facts, "event": EventType.DLC}).action is None
    review = rule(when={"series": ["halo"]}, action="review", importance=5)
    found = judge([both, review], **facts)
    assert (found.action, found.importance) == ("skip", 5)  # the strictest one


@pytest.mark.parametrize("bad", [
    {"when": {}, "action": "skip"},
    {"when": {"words": ["x"]}},
    {"when": {"words": ["x"]}, "action": "publish"},
])  # fmt: skip
def test_rules_that_make_no_sense(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        rule(**bad)


def test_a_rule_names_only_what_exists() -> None:
    config = real_config()
    wrong = config.editorial.model_dump() | {
        "rules": [{"id": "typo", "when": {"sources": ["nobody"]}, "action": "skip"}]
    }
    with pytest.raises(ValidationError, match="unknown sources"):
        AppConfig.model_validate({**{k: getattr(config, k) for k in AppConfig.model_fields}, "editorial": wrong})  # fmt: skip


async def test_rules_before_and_after_the_ai(h: Harness) -> None:
    editorial_with(h, rules=[
        rule(id="no-garden", when={"words": ["garden"]}, action="skip"),
        rule(id="ask-me", when={"events": ["cancellation"]}, action="review"),
        rule(id="less", when={"sources": ["beta"]}, importance=-20),
    ])  # fmt: skip
    assert h.ai is not None
    skipped = await publish(h, A, "A tiny studio shows its garden game", "A garden game.")
    assert (skipped.status, skipped.status_reason) == ("filtered", "rule:no-garden")
    assert h.ai.calls == []  # left out before it costs anything
    asked = await big(h)
    assert (asked.status, asked.review_reason) == ("pending_review", "rule:ask-me")
    assert "قاعدهٔ شما" in private(h)[-1]["text"]
    text = await ask(h, "/rules")
    assert "no-garden" in text and "کنار گذاشتن" in text and "سقف روزانهٔ آپدیت" in text


async def test_the_daily_limit_of_a_kind(h: Harness) -> None:
    editorial_with(h, daily_limits={EventType.TRAILER: 1})
    pipeline_with(h, breaking={"min_importance": 75})
    names = {"names": [], "event_type": "trailer"}
    one = await big(h, "Halo shows a trailer", body="Halo shows a trailer.", importance={}, **names)
    two = await big(h, "Doom shows a trailer", body="Doom shows a trailer.", importance={}, **names)
    three = await big(h, "Fable shows a trailer", body="Fable shows a trailer.", **names)
    assert [a.status for a in (one, two)] == ["published", "filtered"]
    assert two.review_reason == "daily_limit:trailer"
    assert (three.importance_score or 0) >= 75 and three.status == "published"


# ------------------------------------------------------------------ digests

EVENING = datetime(2026, 12, 18, 21, 5, tzinfo=UTC)  # Friday; English channels use UTC
TITLES = ["Halo gets a co-op mode", "Doom gets a horde mode", "Portal gets a level editor", "Tetris gets a chess mode"]  # fmt: skip


async def some_news(h: Harness, titles: list[str] = TITLES) -> None:
    for n, title in enumerate(titles):
        await publish(h, A if n % 2 else B, title, f"{title}, the studio has announced.")


async def test_the_daily_digest_repeats_the_channel_once(h: Harness) -> None:
    pipeline_with(h, publish={"quiet_from": None})
    await some_news(h)
    assert len(channel(h)) == 4
    h.clock.current = EVENING
    summary = await h.run()
    assert summary.publish["digests"] == {"en": "daily:sent"}
    text = channel(h)[-1]
    assert "🗞 <b>Daily digest</b> · December 18, 2026" in text
    assert all(t in text for t in TITLES) and "https://t.me/c/1234567890/" in text
    for _ in range(3):
        await again(h, minutes=15)
    assert len(channel(h)) == 5
    post = next(p for p in await rows(h, PublishedPost) if p.article_id is None)
    assert post.idempotency_key.startswith("digest:daily:2026-12-18:")


async def test_no_digest_of_a_quiet_day_or_when_off(h: Harness) -> None:
    await some_news(h, TITLES[:3])
    h.clock.current = EVENING
    assert "digests" not in (await h.run()).publish
    await some_news(h, TITLES[3:])
    before = len(channel(h))
    pipeline_with(h, digest={"daily": False})
    await again(h, minutes=1)
    assert len(channel(h)) == before


async def test_the_weekly_digest_replaces_sundays_daily_one(h: Harness) -> None:
    await some_news(h, [*TITLES, "Celeste gets a photo mode", "Hades gets a boss rush"])
    h.clock.current = datetime(2026, 12, 20, 19, 1, tzinfo=UTC)
    assert (await h.run()).publish["digests"] == {"en": "weekly:sent"}
    assert "Weekly digest</b> · December 14 – December 20, 2026" in channel(h)[-1]
    h.clock.current += timedelta(hours=2, minutes=30)
    assert "digests" not in (await h.run()).publish


async def test_a_digest_with_an_unknown_outcome_is_never_sent_again(h: Harness) -> None:
    await some_news(h)
    h.clock.current = EVENING
    h.telegram.fail("sendMessage", uncertain())
    assert (await h.run()).publish["digests"] == {"en": "daily:uncertain"}
    sent = len(channel(h))
    await again(h, minutes=15)
    assert len(channel(h)) == sent


async def test_a_refused_digest_is_tried_again(h: Harness) -> None:
    await some_news(h)
    h.clock.current = EVENING
    h.telegram.fail("sendMessage", not_sent(500, "Internal"))
    assert (await h.run()).publish["digests"] == {"en": "daily:failed"}
    assert (await again(h, minutes=15)).publish["digests"] == {"en": "daily:sent"}


async def test_paused_means_no_digest(h: Harness) -> None:
    await some_news(h)
    await ask(h, "/pause")
    h.clock.current = EVENING
    assert "digests" not in (await h.run()).publish


def test_digests_in_all_13_languages() -> None:
    config = real_config()
    rules = Rules(config)
    for code, pack in config.languages.languages.items():
        for kind in ("daily", "weekly"):
            text = render_digest(rules=rules[code], kind=kind, when="x", lines=[DigestLine("🎮", "A <b> & B", "https://a.b/c")], trending=["Halo"])  # fmt: skip
            assert pack.labels[kind] in text and pack.labels["trending"] in text
            assert "A &lt;b&gt; &amp; B" in text
        if code != "en":
            english = config.languages.languages["en"].labels
            assert all(pack.labels[k] != english[k] for k in ("daily", "weekly", "trending"))


def test_a_long_digest_loses_its_least_important_lines() -> None:
    lines = [DigestLine("🎮", f"{n} " + "x" * 300, "https://a.b/c") for n in range(20)]
    text = render_digest(rules=Rules(real_config())["en"], kind="daily", when="x", lines=lines)
    assert len(text) <= 4096 and ">0 x" in text and ">19 x" not in text


# ------------------------------------------------------------------ trends

DAY = timedelta(days=1)


def mention(name: str, story_id: str, **ago: float) -> Mention:
    return Mention(NOW - timedelta(**ago), name.lower(), name, story_id)


def test_trends_need_a_rise_and_a_history() -> None:
    cfg = TrendsConfig()
    now = [mention("Halo", f"s{n}", hours=n + 1) for n in range(4)]
    assert trends(now, NOW, DAY, cfg, NOW - DAY) == []  # everything is new: no trend
    old = [mention("Zelda", f"z{d}-{n}", days=d, hours=2) for d in range(1, 6) for n in range(4)]
    usual = [mention("Zelda", f"zz{n}", hours=n + 1) for n in range(4)]
    (found,) = trends([*now, *old, *usual], NOW, DAY, cfg, NOW - 6 * DAY)
    assert (found.name, found.count) == ("Halo", 4) and found.ratio == 8.0
    copies = [mention("Doom", "one-story", hours=n + 1) for n in range(9)]
    assert trends([*copies, *old], NOW, DAY, cfg, NOW - 6 * DAY) == []


async def test_trends_from_stored_news(h: Harness) -> None:
    await publish(h, A, "Celeste gets a photo mode", "x")
    h.clock.advance(days=4)
    titles = [
        "Halo returns with a new campaign",
        "Composer shares unused music of Halo",
        "Players rebuild Blood Gulch in the Halo map editor",
        "Anniversary stream of Halo raises money for hospitals",
        "Second Halo novel goes to the printers",
    ]
    for n, title in enumerate(titles):
        await publish(h, A if n % 2 else B, title, title)
    text = await ask(h, "/trends")
    assert "Halo: ۵ ماجرا" in text and "Celeste" not in text


async def test_statistics(h: Harness) -> None:
    found = await big(h, accusation=True)
    tap(h, f"rv:a:{found.id}")
    await again(h, minutes=1)
    text = await ask(h, "/stats 7")
    assert "آمار ۷ روز" in text and "فوری: ۱" in text and "تصمیم‌های شما: تأیید ۱" in text
    assert "en ۱" in text and "دقیقه" in text
    assert "۲۴ ساعت" in await ask(h, "/stats")


# ------------------------------------------------------------------ dashboard

TOKEN = "dashboard-token-of-tests"


async def test_the_dashboard_only_reads_and_only_with_the_token(h: Harness) -> None:
    await big(h)
    await big(h, "Halo is sued", B, body="Halo is sued, a court has announced.", event_type="legal", names=[])  # fmt: skip
    app = create_app(h.config, h.engine, SecretStr(TOKEN), h.clock, "test")
    paths = [r.path for r in app.routes if getattr(r, "path", "").startswith("/api/")]
    assert len(paths) == 9
    for route in app.routes:
        assert set(getattr(route, "methods", {"GET"})) <= {"GET", "HEAD"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in paths:
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
                assert (await client.get(path, headers=headers)).status_code == 401, path
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        found = {path: (await client.get(path)) for path in paths}
        assert {r.status_code for r in found.values()} == {200}
        overview = found["/api/overview"].json()
        assert (overview["waiting"], overview["breaking_24h"], overview["mode"]) == (1, 1, "test")
        assert found["/api/articles"].json()[0]["title"] == "Halo is sued"
        assert len(found["/api/languages"].json()) == 13
        assert (await client.get("/api/articles?status=nothing")).status_code == 400
        page = await client.get("/")
        assert page.status_code == 200 and "Wanger Gaming News" in page.text
        assert "default-src 'none'" in page.headers["content-security-policy"]
        for name in ("/app.js", "/app.css"):
            assert (await client.get(name)).status_code == 200
        assert (await client.post("/api/overview")).status_code == 405
        everything = "".join(r.text for r in found.values())
        assert TOKEN not in everything and "content_original" not in everything


def test_a_short_token_is_refused(h: Harness) -> None:
    with pytest.raises(ValueError, match="16"):
        create_app(h.config, h.engine, SecretStr("short"), h.clock)


# ------------------------------------------------------------------ the mother bot


class FakeMother:
    def __init__(self) -> None:
        self.got: list[dict[str, Any]] = []
        self.broken = False

    async def send(self, kind: str, payload: dict[str, Any]) -> bool:
        self.got.append(payload)
        if self.broken:
            raise RuntimeError("down")
        return True


async def test_the_mother_bot_hears_only_of_events(h: Harness) -> None:
    mother = FakeMother()
    deps = h.deps
    h.pipeline = lambda: Pipeline(replace(deps(), mother=mother))  # type: ignore[method-assign]
    await again(h, minutes=5)
    assert mother.got == []
    await big(h)
    (report,) = mother.got
    assert (report["published"], report["errors"], report["phase"]) == (1, 0, 5)
    assert "Fable" not in json.dumps(report)  # counts and ids only
    mother.broken = True
    other = await publish(h, B, "Halo gets a co-op mode", "Halo gets a co-op mode.")
    assert other.status == "published"
    h.mode = PublishMode.DRY_RUN
    await publish(h, A, "Doom gets a horde mode", "Doom gets a horde mode.")
    assert len(mother.got) == 2


async def test_the_signature_of_a_report() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200 if len(seen) == 1 else 302, headers={"Location": "https://x.y/"})

    guard = UrlGuard(StaticResolver({"inside.example": "10.0.0.1"}, default=PUBLIC_IP), [443])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url, secret = SecretStr("https://mother.example/hook"), SecretStr("shared")
        mother = MotherWebhook(url, secret, client, guard, clock=lambda: 1000.0)
        assert await mother.send("run", {"published": 1})
        request = seen[0]
        expected = hmac.new(b"shared", b"1000." + request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Wanger-Signature"] == f"sha256={expected}"
        assert json.loads(request.content)["bot"] == "wanger-gaming"
        assert not await mother.send("run", {})  # a redirect is not followed
        inside = MotherWebhook(SecretStr("https://inside.example/"), secret, client, guard)
        assert not await inside.send("run", {}) and len(seen) == 2
        with pytest.raises(ValueError, match="https"):
            MotherWebhook(SecretStr("http://mother.example/"), secret, client, guard)


async def test_each_channel_has_its_own_evening(h: Harness) -> None:
    """21:05 in Moscow is 18:05 UTC: the Russian digest is due, the English one is not."""
    with_languages(h, "en", "ru")
    digest = h.pipeline().digest
    moment = datetime(2026, 12, 18, 18, 5, tzinfo=UTC)
    assert digest.due(moment, "ru") == ("daily", "2026-12-18") and digest.due(moment, "en") is None
