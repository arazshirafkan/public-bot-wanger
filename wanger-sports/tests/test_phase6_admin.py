"""Phase 6: the editorial rules engine, admin settings (/settings /pause /sources /sports …),
analytics and AI cost, digests, reliability history and the mother-bot webhook."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr, ValidationError

from wanger_sports.adapters.http.ssrf import StaticResolver, UrlGuard
from wanger_sports.adapters.mother.webhook import MotherWebhook, sign
from wanger_sports.config.loader import load_config
from wanger_sports.config.models import DigestConfig, RulesFile
from wanger_sports.db.tables import Article, SourceReliabilityHistory
from wanger_sports.domain import admin_settings as adm
from wanger_sports.domain import digest as dg
from wanger_sports.domain import rules
from wanger_sports.domain.enums import RunStatus
from wanger_sports.domain.reliability import suggest
from wanger_sports.services.mother import payload

from .conftest import (
    OWNER_ID,
    ROOT,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    make_config,
    rss,
    source,
)
from .fake_ai import FakeAI

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

# ------------------------------------------------------------------ rules engine (pure)


def test_rules_grammar() -> None:
    facts = {"event_type": "transfer_rumor", "confidence": 60, "sport": "football", "x": 1}
    ok = [
        "event_type == transfer_rumor and confidence < 70",
        "confidence >= 60",
        "sport in [football, futsal]",
        "sport not in ['tennis']",
        "not (confidence > 90) and event_type != 'transfer'",
        "importance > 90 or confidence <= 60",
        "competition == null",
    ]
    for text in ok:
        assert rules.evaluate(rules.parse(text), facts), text
    assert not rules.evaluate(rules.parse("importance > 10"), facts)  # missing → false
    assert not rules.evaluate(rules.parse("sport > 3"), facts)  # type mismatch → false
    for bad in (
        "",
        "unknown_field == 1",
        "confidence ===  1",
        "(confidence > 1",
        "confidence > 1 extra",
        "sport in [a, b",
        "__import__('os')",
    ):
        with pytest.raises(rules.RuleError):
            rules.parse(bad)


def test_rules_apply_later_wins_and_confidence() -> None:
    compiled = [
        rules.compile_rule("a", "confidence < 70", {"human_review": True, "priority": "low"}),
        rules.compile_rule("b", "importance > 90", {"priority": "critical", "breaking": True}),
        rules.compile_rule("c", "official_confirmation == true", {"confidence_min": 95}),
    ]
    out = rules.apply(compiled, {"confidence": 60, "importance": 95})
    assert out.matched == ["a", "b"] and out.human_review
    assert out.priority == rules.PRIORITIES["critical"] and out.breaking is True
    official = rules.apply(compiled, {"official_confirmation": True, "confidence": 80})
    assert official.apply_confidence(80, guard_passed=True, contradicted=False) == 95
    # never lifts what failed the guard or is contradicted
    assert official.apply_confidence(40, guard_passed=False, contradicted=False) == 40
    assert official.apply_confidence(55, guard_passed=True, contradicted=True) == 55
    with pytest.raises(rules.RuleError):
        rules.compile_rule("x", "confidence > 1", {"publish_now": True})
    with pytest.raises(rules.RuleError):
        rules.compile_rule("x", "confidence > 1", {"priority": "urgent"})
    with pytest.raises(rules.RuleError):
        rules.compile_rule("x", "confidence > 1", {"confidence_min": 120})


def test_rules_file_validation_and_optional_loader(tmp_path: Any) -> None:
    with pytest.raises(ValidationError):
        RulesFile.model_validate({"rules": [{"name": "r", "when": "nope == 1", "then": {}}]})
    with pytest.raises(ValidationError):
        RulesFile.model_validate(
            {
                "rules": [
                    {"name": "r", "when": "confidence > 1", "then": {}},
                    {"name": "r", "when": "confidence > 2", "then": {}},
                ]
            }
        )
    real = load_config(ROOT / "config", env={})
    assert [r.name for r in real.rules.rules][:2] == ["rumour-needs-review", "very-important-first"]
    # rules.yaml is optional: a config folder without it loads with no rules
    folder = tmp_path / "config"
    folder.mkdir()
    for path in (ROOT / "config").glob("*.yaml"):
        if path.name != "rules.yaml":
            (folder / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    assert load_config(folder, env={}).rules.rules == []


# ------------------------------------------------------------------ admin settings (pure)


def test_admin_overrides_are_bounded() -> None:
    spec = adm.OVERRIDES["min_confidence"]
    assert spec.parse("۷۰") == 70
    with pytest.raises(ValueError):
        spec.parse("10")  # never below 50
    with pytest.raises(ValueError):
        adm.OVERRIDES["mode"].parse("yolo")
    state = adm.AdminState.of(
        {
            adm.OVERRIDES_KEY: {"min_confidence": 20, "max_posts": 2, "bogus": 1, "mode": "manual"},
            adm.PAUSED_KEY: True,
            adm.SOURCES_OFF_KEY: ["b", "a", "a"],
        }
    )
    assert state.overrides == {"max_posts": 2, "mode": "manual"}  # a bad stored value is dropped
    assert state.sources_off == ["a", "b"] and state.paused


def test_admin_apply() -> None:
    base = make_config([source("src-a", "https://a.example/rss"), source("src-b", "https://b")])
    assert adm.apply(base, adm.AdminState()) is base
    state = adm.AdminState(
        overrides={"min_confidence": 75, "breaking": 70, "max_posts": 2, "daily_hour": 9},
        sources_off=["src-b"],
    )
    cfg = adm.apply(base, state)
    assert cfg.editorial.auto_publish.min_confidence == 75
    assert cfg.pipeline.breaking.importance_at_least == 70
    assert cfg.pipeline.publish.max_posts_per_run == 2
    assert cfg.pipeline.digest.daily_hour == 9
    assert [s.id for s in cfg.active_sources] == ["src-a"]
    assert base.source("src-b").active  # type: ignore[union-attr]  # the base is untouched
    paused = adm.apply(base, adm.AdminState(paused=True))
    assert paused.pipeline.publish.max_posts_per_run == 0
    assert not paused.pipeline.sports_data.result_posts
    assert paused.pipeline.sports_data.fixtures_post_hour is None
    assert not paused.pipeline.digest.enabled


# ------------------------------------------------------------------ digest, reliability (pure)


def d_item(sport: str, importance: int, n: int = 0) -> dg.DigestItem:
    return dg.DigestItem(sport, f"{sport} {n}", None, importance, NOW + timedelta(minutes=n))


def test_daily_sections() -> None:
    cfg = DigestConfig(min_importance=50, per_sport=2, max_sports=2, min_items=3)
    items = [
        d_item("football", 60, 1),
        d_item("football", 90, 2),
        d_item("football", 70, 3),
        d_item("volleyball", 95, 4),
        d_item("tennis", 55, 5),
        d_item("chess", 10, 6),  # not important: no section
    ]
    sections = dg.daily_sections(items, cfg, {"football": 100})
    assert [s.sport for s in sections] == ["volleyball", "football"]
    assert [i.importance for i in sections[1].items] == [90, 70]
    assert dg.daily_sections(items[:2], cfg, {}) == []  # too few
    assert [i.importance for i in dg.weekly_top(items, cfg)][:2] == [95, 90]


def test_digest_due() -> None:
    cfg = DigestConfig(daily_hour=22, weekly_weekday=5, weekly_hour=21)
    tehran_21 = datetime(2026, 12, 18, 17, 30, tzinfo=UTC)  # Friday 21:00 Tehran
    assert dg.daily_due(tehran_21, cfg, "Asia/Tehran") is None
    assert dg.daily_due(tehran_21 + timedelta(hours=1), cfg, "Asia/Tehran") == tehran_21.date()
    assert dg.weekly_due(tehran_21, cfg, "Asia/Tehran") == "2026-W51"
    assert dg.weekly_due(tehran_21 - timedelta(hours=1), cfg, "Asia/Tehran") is None
    assert dg.daily_due(tehran_21, DigestConfig(enabled=False), "Asia/Tehran") is None


def test_reliability_suggestion() -> None:
    assert suggest(80, {"published": 3}) is None
    down = suggest(80, {"published": 7, "rejected": 5})
    assert down is not None and down.delta == -10
    up = suggest(60, {"published": 25})
    assert up is not None and up.delta == 5
    assert suggest(90, {"published": 25}) is None


# ------------------------------------------------------------------ mother webhook


def test_mother_payload_only_when_something_happened() -> None:
    assert payload({"publish": {"sent": 0}, "review": {}, "errors": []}, 0) is None
    body = payload({"run_id": "r", "status": "ok", "publish": {"sent": 2}, "errors": ["x"]}, 4)
    assert body is not None
    assert body["published"] == 2 and body["errors"] == 1 and body["pending_review"] == 4
    assert "token" not in json.dumps(body).lower()


async def test_mother_webhook_signs_and_guards() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        public = UrlGuard(StaticResolver({}, default=["93.184.216.34"]), [443])
        hook = MotherWebhook(
            SecretStr("https://mother.example/hook"), SecretStr("s3cret"), client, public, lambda: 1
        )
        assert await hook.send("run", {"a": 1})
        req = seen[0]
        assert req.headers["X-Wanger-Timestamp"] == "1"
        assert req.headers["X-Wanger-Signature"] == sign("s3cret", "1", req.content)
        assert req.headers["X-Wanger-Event"] == "run"
        document = json.loads(req.content)
        assert document["bot"] == "wanger-sports" and document["payload"] == {"a": 1}
        private = UrlGuard(StaticResolver({}, default=["10.0.0.5"]), [443])
        blocked = MotherWebhook(
            SecretStr("https://mother.example/hook"), SecretStr("s"), client, private
        )
        assert not await blocked.send("run", {"a": 1}) and len(seen) == 1
    with pytest.raises(ValueError):
        MotherWebhook(SecretStr("http://mother.example"), SecretStr("s"), client, public)


# ------------------------------------------------------------------ pipeline

A_URL, B_URL = "https://a.example/rss", "https://b.example/rss"
BIG = {
    "event_type": "record",
    "importance": {"significance": 7, "stage": 7, "international_scope": 7, "rarity": 7},
}


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    for i, url in enumerate((A_URL, B_URL)):
        server.add(url, rss([{"title": f"Baseline {i}", "link": f"https://n.example/b{i}"}]))
    async with server.client() as http:
        harness = Harness(
            engine=engine,
            config=make_config(
                [
                    source(sid, url, sport="football", name=sid.upper(), priority=100)
                    for sid, url in (("src-a", A_URL), ("src-b", B_URL))
                ]
            ),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(drafts={"record": BIG}),
        )
        assert (await harness.run()).status is RunStatus.OK
        yield harness


def item(n: int, title: str) -> dict[str, Any]:
    return {"title": title, "link": f"https://n.example/{n}"}


async def publish(h: Harness, url: str, *items: dict[str, Any]) -> None:
    h.server.add(url, rss(list(items)))
    h.clock.advance(minutes=15)
    assert (await h.run()).status is RunStatus.OK


def channel(h: Harness) -> list[str]:
    chat = h.chat.api_value if h.chat else ""
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == chat]


def command(update_id: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 100 + update_id,
            "date": 1,
            "chat": {"id": OWNER_ID, "type": "private"},
            "from": {"id": OWNER_ID, "first_name": "O"},
            "text": text,
        },
    }


def replies(h: Harness) -> list[str]:
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]


_UPDATE = [0]


async def commands(h: Harness, *texts: str) -> list[str]:
    before = len(replies(h))
    updates = []
    for text in texts:
        _UPDATE[0] += 1
        updates.append(command(_UPDATE[0], text))
    h.telegram.updates = updates
    h.clock.advance(minutes=5)
    await h.run()
    return replies(h)[before:]


async def test_rule_sends_to_human_and_reorders(h: Harness) -> None:
    h.config = h.config.model_copy(
        update={
            "rules": RulesFile.model_validate(
                {
                    "rules": [
                        {
                            "name": "hold-records",
                            "when": "event_type == record",
                            "then": {"hold": True},
                        },
                        {
                            "name": "football-first",
                            "when": "sport == football",
                            "then": {"priority": "critical"},
                        },
                    ]
                }
            )
        }
    )
    await publish(
        h,
        A_URL,
        item(1, "Haaland breaks the all-time scoring record in Norway"),
        item(2, "Arsenal sign a new kit sponsor for next season"),
    )
    async with h.repos() as repos:
        rows = {
            a.title_original: a
            for a in (await repos.session.scalars(sa.select(Article).where(Article.id > 2))).all()
        }
    held = rows["Haaland breaks the all-time scoring record in Norway"]
    assert held.status == "held" and held.review_reason == "rule:hold-records,football-first"
    assert held.scores and held.scores["rules"] == ["hold-records", "football-first"]
    other = rows["Arsenal sign a new kit sponsor for next season"]
    assert other.status == "published" and other.scores["rules"] == ["football-first"]
    pending = await commands(h, "/pending")
    assert any("قاعدهٔ سردبیری" in r for r in pending)


async def test_pause_resume_and_settings(h: Harness) -> None:
    answers = await commands(h, "/pause", "/settings", "/settings min_confidence 10")
    assert any("⏸" in r for r in answers)
    assert any("⚙️ <b>تنظیمات</b>" in r and "min_confidence" in r for r in answers)
    assert any("مقدار نامعتبر" in r for r in answers)
    await publish(h, A_URL, item(1, "Arsenal sign a new kit sponsor for next season"))
    assert channel(h) == []  # paused: nothing reaches the channel
    answers = await commands(h, "/resume", "/settings max_posts 1")
    assert any("▶️" in r for r in answers) and any("✅" in r for r in answers)
    await publish(
        h,
        A_URL,
        item(2, "Chelsea open their new training centre today"),
        item(3, "Liverpool announce a summer tour of Japan"),
    )
    assert len(channel(h)) == 1  # max_posts 1 (the paused item and one more wait)
    answers = await commands(h, "/settings max_posts reset", "/settings nope 1")
    assert any("مقدار فایل" in r for r in answers) and any("کلید ناشناخته" in r for r in answers)


async def test_sources_and_sports_switches(h: Harness) -> None:
    answers = await commands(h, "/sources off src-b", "/sources off nope", "/sources")
    assert any("SRC-B خاموش" in r for r in answers)
    assert any("منبعی با شناسهٔ" in r for r in answers)
    assert any("📡 <b>منابع</b>" in r and "⏹ خاموش (ادمین)" in r for r in answers)
    h.clock.advance(minutes=5)
    await h.run()  # a change applies from the next run
    async with h.repos() as repos:
        by_id = {s.id: s for s in await repos.sources.all_sources()}
    assert not by_id["src-b"].active and by_id["src-a"].active
    await commands(h, "/sources on src-b", "/sports off football")
    await publish(h, A_URL, item(1, "Arsenal sign a new kit sponsor for next season"))
    assert channel(h) == []
    async with h.repos() as repos:
        by_id = {s.id: s for s in await repos.sources.all_sources()}
        skipped = await repos.articles.status_counts()
    assert by_id["src-b"].active and skipped.get("skipped") == 1
    answers = await commands(h, "/sports on football", "/sports")
    assert any("🏟 <b>رشته‌ها</b>" in r for r in answers)


async def test_info_commands(h: Harness) -> None:
    await publish(h, A_URL, item(1, "Arsenal sign a new kit sponsor for next season"))
    answers = await commands(h, "/stats", "/ai", "/rules", "/leagues", "/channel", "/live", "/help")
    joined = "\n".join(answers)
    assert "📈 <b>آمار ۲۴ ساعت گذشته</b>" in joined and "پست خبری: ۱" in joined
    assert "🤖 <b>مصرف AI</b>" in joined and "summarize" in joined
    assert "rumour-needs-review" in joined
    assert "🏆 <b>لیگ‌ها و مسابقات</b>" in joined and "[PL]" in joined
    assert "📣 <b>کانال</b>" in joined and "test" in joined
    assert "🔴 <b>نتایج زنده</b>" in joined and "رایگان" in joined
    assert "/pause" in joined


async def test_daily_digest_once(h: Harness) -> None:
    h.config = h.config.model_copy(
        update={
            "pipeline": h.config.pipeline.model_copy(
                update={"digest": DigestConfig(daily_hour=17, min_importance=0, min_items=2)}
            )
        }
    )
    await publish(
        h,
        A_URL,
        item(1, "Arsenal sign a new kit sponsor for next season"),
        item(2, "Chelsea open their new training centre today"),
    )
    assert len(channel(h)) == 2
    h.clock.current = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)  # 17:30 Tehran
    await h.run()
    await h.run()
    digests = [p for p in channel(h) if "Wanger Sports Daily" in p]
    assert len(digests) == 1
    assert "⚽" in digests[0] and "https://t.me/c/1234567890/" in digests[0]


async def test_reliability_history(h: Harness) -> None:
    async with h.repos() as repos:
        first = await repos.sources.reliability_history()
    assert {r.source_id for r in first} == {"src-a", "src-b"} and first[0].old_score is None
    sources = [
        s.model_copy(update={"reliability_score": 60}) if s.id == "src-a" else s
        for s in h.config.sources.sources
    ]
    h.config = h.config.model_copy(
        update={"sources": h.config.sources.model_copy(update={"sources": sources})}
    )
    h.clock.advance(minutes=5)
    await h.run()
    await h.run()
    async with h.repos() as repos:
        rows = (
            await repos.session.scalars(
                sa.select(SourceReliabilityHistory).order_by(SourceReliabilityHistory.id)
            )
        ).all()
    assert [(r.source_id, r.old_score, r.new_score) for r in rows[2:]] == [("src-a", 80, 60)]
