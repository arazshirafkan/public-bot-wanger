"""Phase 5: breaking rules and hourly cap, trending (pure + alerts), transfer sagas, story
timelines and related news."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from wanger_sports.config.models import BreakingConfig
from wanger_sports.db.tables import Article, TrendingTopic
from wanger_sports.domain.breaking import decide, prune
from wanger_sports.domain.enums import RunStatus
from wanger_sports.domain.trending import Mention, SagaStep, saga_path, trends

from .conftest import (
    OWNER_ID,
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
CFG = BreakingConfig(importance_at_least=85, max_per_hour=2)


# ------------------------------------------------------------------ breaking (pure)


def test_breaking_thresholds_and_cap() -> None:
    def d(event: str, imp: int, age: float = 0.2, recent: list[datetime] | None = None) -> Any:
        return decide(
            event_type=event, importance=imp, age_hours=age, cfg=CFG, recent=recent or [], now=NOW
        )

    assert d("other", 90).breaking and d("other", 90).reason == "importance"
    assert not d("other", 80).breaking
    assert d("transfer", 76).reason == "event:transfer"  # C6 kind: a lower threshold
    assert d("death_obituary", 55).breaking
    assert d("other", 99, age=2).reason == "stale"
    two = [NOW - timedelta(minutes=10), NOW - timedelta(minutes=50)]
    assert d("other", 99, recent=two).reason == "capped"
    assert d("other", 99, recent=[NOW - timedelta(minutes=70), *two[:1]]).breaking
    assert prune([NOW - timedelta(hours=2), NOW], NOW) == [NOW]
    off = BreakingConfig(enabled=False)
    assert not decide(
        event_type="x", importance=100, age_hours=0, cfg=off, recent=[], now=NOW
    ).breaking


# ------------------------------------------------------------------ trending (pure)


def m(minutes_ago: float, key: str, story: str, kind: str = "player") -> Mention:
    return Mention(NOW - timedelta(minutes=minutes_ago), key, key.title(), kind, story)


def test_trending_counts_stories_not_copies() -> None:
    hot = [m(5, "mbappe", "s1"), m(10, "mbappe", "s2"), m(20, "mbappe", "s3")]
    copies = [m(5, "salah", "s9"), m(6, "salah", "s9"), m(7, "salah", "s9"), m(8, "salah", "s9")]
    usual = [m(20 * i, "kane", f"k{i}") for i in range(2, 200)] + [
        m(1, "kane", "kx"),
        m(2, "kane", "ky"),
        m(3, "kane", "kz"),
    ]
    found = trends([*hot, *copies, *usual], NOW, min_count=3, min_ratio=3)
    keys = [t.key for t in found]
    assert keys[0] == "mbappe" and "salah" not in keys  # one story copied 4× is not a trend
    assert "kane" not in keys  # always in the news: not "rising"
    top = found[0]
    assert top.count == 3 and top.window_minutes == 30 and top.as_dict()["ratio"] >= 3


def test_saga_path() -> None:
    steps = [
        SagaStep(NOW, "official", "official_transfer", "Chelsea", "club"),
        SagaStep(NOW - timedelta(days=3), "rumor", "interest", "Chelsea", "a"),
        SagaStep(NOW - timedelta(days=2), "rumor", "bid", "Chelsea", "b"),
        SagaStep(NOW - timedelta(days=1), "strong_report", "advanced_negotiation", "Chelsea", "c"),
    ]
    assert saga_path(steps) == "🔴 → 🟡 → 🔵"


# ------------------------------------------------------------------ pipeline

A_URL, B_URL, C_URL = "https://a.example/rss", "https://b.example/rss", "https://c.example/rss"
DERBY = {
    "event_type": "match_result",
    "entities": [
        {"fa": "اینتر", "original": "Inter", "type": "team"},
        {"fa": "میلان", "original": "Milan", "type": "team"},
    ],
}
PREVIEW = {**DERBY, "event_type": "match_preview"}
BIG = {
    "event_type": "record",
    "importance": {"significance": 7, "stage": 7, "international_scope": 7, "rarity": 7},
}


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    for i, url in enumerate((A_URL, B_URL, C_URL)):
        server.add(url, rss([{"title": f"Baseline {i}", "link": f"https://n.example/b{i}"}]))
    async with server.client() as http:
        harness = Harness(
            engine=engine,
            config=make_config(
                [
                    source(sid, url, sport="football", name=sid.upper(), priority=100)
                    for sid, url in (("src-a", A_URL), ("src-b", B_URL), ("src-c", C_URL))
                ]
            ),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(drafts={"Coppa": PREVIEW, "Inter": DERBY, "record": BIG}),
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


async def test_breaking_is_capped_per_hour(h: Harness) -> None:
    h.config = h.config.model_copy(
        update={
            "pipeline": h.config.pipeline.model_copy(
                update={
                    "breaking": BreakingConfig(
                        importance_at_least=60,
                        max_per_hour=1,
                        max_age_hours=3,
                        event_thresholds={},
                    )
                }
            )
        }
    )
    await publish(
        h,
        A_URL,
        item(1, "Haaland breaks the all-time scoring record in Norway"),
        item(2, "Messi sets a new assists record in the league"),
    )
    posts = channel(h)
    assert len(posts) == 2
    assert sum(p.startswith("🚨") for p in posts) == 1  # the second one is not 🚨


async def test_related_news_and_story_command(h: Harness) -> None:
    await publish(h, A_URL, item(1, "Inter beat Milan 3-1 in the Milan derby"))
    await publish(h, B_URL, item(2, "Inter and Milan meet again in the Coppa Italia semi-final"))
    posts = channel(h)
    assert len(posts) == 2
    assert "📎 مرتبط:" in posts[1] and "https://n.example/1" in posts[1]
    assert "📎" not in posts[0]
    async with h.repos() as repos:
        derby = (
            await repos.session.scalars(sa.select(Article).where(Article.story_role == "lead"))
        ).first()
    assert derby is not None
    h.telegram.updates = [command(1, f"/story {derby.story_id}"), command(2, "/story x")]
    h.clock.advance(minutes=10)
    await h.run()
    answers = replies(h)
    assert any("🧵 <b>داستان" in r and "اولین گزارش" in r and "منتشر شد" in r for r in answers)
    assert any("شمارهٔ داستان لازم است" in r for r in answers)


async def test_trending_alerts_once_and_trending_command(h: Harness) -> None:
    ai = h.ai
    assert isinstance(ai, FakeAI)
    titles = [
        "Mbappe scores a hat-trick against Lyon",
        "Mbappe named player of the month in France",
        "Mbappe to miss the national team friendly",
        "Mbappe opens his own football academy in Paris",
    ]
    for t in titles:
        ai.drafts[t] = {
            "event_type": "other",
            "entities": [{"fa": "امباپه", "original": "Mbappe", "type": "player"}],
        }
    await publish(h, A_URL, *[item(10 + i, t) for i, t in enumerate(titles[:2])])
    await publish(h, C_URL, *[item(20 + i, t) for i, t in enumerate(titles[2:])])
    alerts = [r for r in replies(h) if "📈 <b>ترند</b>" in r]
    assert len(alerts) == 1 and "Mbappe" in alerts[0]
    h.telegram.updates = [command(1, "/trending")]
    h.clock.advance(minutes=5)
    await h.run()
    assert len([r for r in replies(h) if "📈 <b>ترند</b>" in r]) == 1  # not again
    assert any("📈 <b>ترندهای اخیر</b>" in r and "Mbappe" in r for r in replies(h))
    async with h.repos() as repos:
        rows = (await repos.session.scalars(sa.select(TrendingTopic))).all()
    assert rows and rows[0].alerted_at is not None


async def test_transfers_command(h: Harness) -> None:
    ai = h.ai
    assert isinstance(ai, FakeAI)
    ai.drafts["Kane"] = {
        "event_type": "transfer_rumor",
        "entities": [{"fa": "کین", "original": "Kane", "type": "player"}],
        "transfer": {
            "level": "rumor",
            "transfer_type": "interest",
            "player": "Kane",
            "potential_club": "Arsenal",
            "evidence": "$E",
        },
    }
    await publish(h, A_URL, item(1, "Arsenal interested in Kane, reports say"))
    h.telegram.updates = [
        command(1, "/transfers"),
        command(2, "/transfers Kane"),
        command(3, "/transfers Nobody"),
    ]
    h.clock.advance(minutes=10)
    await h.run()
    answers = replies(h)
    assert any("نقل‌وانتقالات هفتهٔ اخیر" in r and "Arsenal" in r and "🔴" in r for r in answers)
    assert any("پروندهٔ نقل‌وانتقال" in r and "شایعه" in r for r in answers)
    assert any("ثبت نشده" in r for r in answers)
