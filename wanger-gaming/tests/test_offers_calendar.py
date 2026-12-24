"""Phase 4: free games (GamerPower), big sales, the release calendar (IGDB). No network."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from wanger_gaming.adapters.feeds.gamerpower import parse_giveaways
from wanger_gaming.adapters.feeds.parser import FeedParseError
from wanger_gaming.adapters.igdb import CalendarError, IgdbCalendar, entries_of
from wanger_gaming.config.models import ApiConfig, SourceConfig
from wanger_gaming.db.tables import Article, CalendarRow, OfferRow, Translation
from wanger_gaming.domain.gaming import GamingClassifier
from wanger_gaming.domain.languages import PartialDate
from wanger_gaming.domain.offers import CalendarEntry
from wanger_gaming.runtime import calendar_source
from wanger_gaming.services.pipeline import Pipeline
from wanger_gaming.settings import Settings

from .conftest import FIXTURES, NOW, Harness, make_config, real_config, rss, source
from .fake_ai import FakeAI
from .test_multilingual import again, queue, rows, with_languages
from .test_review import OWNER, ask, channel, private
from .test_stories import A, on, story

GIVEAWAYS = (FIXTURES / "giveaways.json").read_bytes()
CFG = real_config().pipeline
GP = "https://api.example/giveaways"


def api_source(**extra: Any) -> SourceConfig:
    api = {"adapter": "gamerpower", "url": GP, "permission": "https://api.example/terms, read"}
    data = {"transport": "api", "rss_url": None, "api_config": api, **extra}
    return source("gamerpower", "", name="GamerPower", **data)


# ------------------------------------------------------------------ free games


def test_only_full_games_of_known_stores_with_an_end() -> None:
    feed = parse_giveaways(GIVEAWAYS, CFG.giveaways, NOW)
    assert [o.game for o in feed.offers] == ["Example Seller", "Dark Example"]
    first, second = feed.offers
    assert first.text == (
        "Example Seller is free to claim on the Epic Games Store until December 24, 2026. "
        "Its regular price is $6.99. You run an antique shop & pay rent."
    )
    assert second.worth == "" and "It is offered for Android and iOS." in second.text
    assert feed.entries[0].published == datetime(2026, 12, 18, 11, 30, tzinfo=UTC)
    assert "&amp;" in feed.entries[0].summary_html  # it is read as HTML later


def test_strange_answers_of_the_api() -> None:
    nothing = b'{"status": 0, "status_message": "No active giveaways available at the moment"}'
    assert parse_giveaways(nothing, CFG.giveaways, NOW).entries == []
    for body in (b"<html>", b'"text"', b"[", b'{"error": 1}'):
        with pytest.raises(FeedParseError):
            parse_giveaways(body, CFG.giveaways, NOW)


def test_an_api_needs_a_written_permission() -> None:
    api = {"adapter": "gamerpower", "url": GP}
    with pytest.raises(ValidationError):
        ApiConfig.model_validate(api)
    with pytest.raises(ValidationError):
        api_source(api_config=None)
    for found in real_config().sources.sources:
        assert found.api_config is None or found.api_config.permission.startswith("https://")


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config([api_source(), source("alpha", A)], max_posts_per_run=20)
    harness.owner_id = OWNER
    harness.ai = FakeAI()
    with_languages(harness, "en")
    harness.server.add(A, rss([]))
    harness.server.add(GP, b"[]")
    await harness.run()
    return harness


async def test_a_free_game_goes_the_way_of_any_news(h: Harness) -> None:
    h.server.add(GP, GIVEAWAYS)
    await again(h, minutes=5)
    posts = channel(h)
    assert len(posts) == 2
    post = next(p for p in posts if "Example Seller" in p)
    assert "🎁 <b>Example Seller is free to claim on the Epic Games Store</b>" in post
    assert "December 24, 2026" in post
    assert ">GamerPower</a>" in post and "gamerpower.com/example-seller" in post
    await again(h, minutes=5)
    assert len(channel(h)) == 2  # never twice
    text = await ask(h, "/free")
    assert "Example Seller" in text and "$6.99" in text and "GamerPower" in text
    h.clock.advance(days=8)
    assert "نیست" in await ask(h, "/free")


async def test_the_first_answer_is_the_baseline(harness: Harness) -> None:
    harness.config = make_config([api_source()], max_posts_per_run=20)
    harness.ai = FakeAI()
    with_languages(harness, "en")
    harness.server.add(GP, GIVEAWAYS)
    await harness.run()
    assert channel(harness) == [] and len(await rows(harness, OfferRow)) == 2


async def test_robots_txt_still_rules_the_feeds(h: Harness) -> None:
    """Only the API with a written permission is read against robots.txt."""
    h.robots = True
    closed = b"User-agent: *\nDisallow: /"
    h.server.add("https://api.example/robots.txt", closed)
    h.server.add("https://alpha.example/robots.txt", closed)
    summary = await again(h, minutes=5)
    assert summary.sources["gamerpower"]["ok"] is True
    assert summary.sources["alpha"]["ok"] is False
    assert "robots" in summary.sources["alpha"]["error"]


# ------------------------------------------------------------------ sales


@pytest.mark.parametrize(
    ("title", "event", "decision"),
    [
        ("PlayStation Store’s Holiday Sale promotion starts December 21", "sale", "publish"),
        ("The Steam Autumn Sale has started with thousands of games", "sale", "publish"),
        ("GOG Winter Sale kicks off with a free game", "sale", "publish"),
        ("Fanatical’s Winter Sale continues this week, with discounts of up to 63% off", None, "x"),
        ("Not Sure What Game to Get For a Switch 2 Gamer? Gift a Card and Save 40% Off", None, "x"),
        ("This Xbox controller drops to $39 on Amazon", None, "x"),
    ],
)
def test_only_the_big_stores_seasonal_sales(title: str, event: str | None, decision: str) -> None:
    config = real_config()
    found = GamingClassifier(config.gaming, config.pipeline.classification).classify(
        title, "", [], language="en", scope=source("alpha", A).scope
    )
    if event is None:
        assert found.decision.value in ("filtered", "irrelevant")
    else:
        assert found.decision.value == decision and found.event_type.value in (event, "free_game")


# ------------------------------------------------------------------ IGDB


def dated(y: int, m: int, d: int, platform: str = "PlayStation 5", **extra: Any) -> dict[str, Any]:
    return {
        "y": y,
        "m": m,
        "d": d,
        "date_format": {"id": 0, "format": "YYYYMMMMDD"},
        "release_region": {"id": 8, "region": "worldwide"},
        "platform": {"id": 1, "name": platform},
        **extra,
    }


def game(name: str, *dates: dict[str, Any], hypes: int = 50) -> dict[str, Any]:
    url = f"https://www.igdb.com/games/{name.lower()}"
    return {"id": 1, "name": name, "url": url, "hypes": hypes, "release_dates": list(dates)}


def fmt(shape: str) -> dict[str, Any]:
    return {"date_format": {"id": 1, "format": shape}}


def test_dates_of_igdb() -> None:
    games = [
        game("Fable", dated(2027, 2, 18), dated(2027, 2, 18, "PC (Microsoft Windows)")),
        game("Vague", dated(2027, 12, 31, **fmt("YYYY")), dated(2027, 3, 31, **fmt("YYYYQ1"))),
        game("Later", dated(2027, 5, 31, **fmt("YYYYMMMM")), dated(2027, 12, 31, **fmt("TBD"))),
        game("Gone", dated(2027, 1, 1, status={"id": 5, "name": "Cancelled"})),
        game("Local", dated(2027, 1, 1, release_region={"id": 5, "region": "japan"})),
        game("Retro", dated(2027, 1, 1, "Commodore 64")),
        game("Empty"),
        "not an object",
    ]
    assert [(e.game, e.platforms, e.date) for e in entries_of(games, CFG.calendar)] == [
        ("Fable", ("PS5", "PC"), PartialDate(2027, 2, 18)),
        ("Vague", ("PS5",), PartialDate(2027)),
        ("Vague", ("PS5",), PartialDate(2027, quarter=1)),
        ("Later", ("PS5",), PartialDate(2027, 5)),
    ]


async def test_requests_of_igdb_and_its_secrets() -> None:
    seen: list[httpx.Request] = []
    status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "id.twitch.tv":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 5000})
        return httpx.Response(status, json=[game("Fable", dated(2027, 2, 18))])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        igdb = IgdbCalendar(client, SecretStr("my-id"), SecretStr("my-secret"), CFG.calendar)
        assert len(await igdb.upcoming(NOW)) == 1
        await igdb.upcoming(NOW)
        hosts = ["id.twitch.tv", "api.igdb.com", "api.igdb.com"]
        assert [r.url.host for r in seen] == hosts  # one login
        assert "secret" not in str(seen[0].url) and b"client_credentials" in seen[0].content
        assert seen[1].headers["authorization"] == "Bearer tok"
        assert seen[1].headers["client-id"] == "my-id"
        query = seen[1].content.decode()
        assert f"first_release_date > {int((NOW - timedelta(days=1)).timestamp())}" in query
        assert "hypes >= 5" in query and "limit 200;" in query
        status = 401
        with pytest.raises(CalendarError) as caught:
            await igdb.upcoming(NOW)
        assert "my-" not in str(caught.value) and "tok" not in str(caught.value)
        status = 200
        await igdb.upcoming(NOW)
        assert seen[-2].url.host == "id.twitch.tv"  # a refused token is not used again


def test_no_credentials_no_calendar() -> None:
    client = httpx.AsyncClient()
    assert calendar_source(Settings(_env_file=None), real_config(), client) is None  # type: ignore[call-arg]
    with_keys = Settings(_env_file=None, igdb_client_id="a", igdb_client_secret="b")  # type: ignore[call-arg, arg-type]
    assert calendar_source(with_keys, real_config(), client) is not None
    assert set(with_keys.secrets()) >= {"a", "b"}


# ------------------------------------------------------------------ the calendar


class FakeCalendar:
    def __init__(self, *entries: CalendarEntry) -> None:
        self.entries = list(entries)
        self.calls = 0
        self.broken = False

    async def upcoming(self, now: datetime) -> list[CalendarEntry]:
        self.calls += 1
        if self.broken:
            raise CalendarError("api.igdb.com: HTTP 500")
        return list(self.entries)


def entry(name: str, m: int, d: int, hypes: int = 50, year: int = 2026) -> CalendarEntry:
    return CalendarEntry(
        name, ("PC", "PS5"), PartialDate(year, m, d), hypes, "https://www.igdb.com/games/x"
    )


MONDAY = datetime(2026, 12, 21, 8, 5, tzinfo=UTC)


@pytest.fixture
async def c(h: Harness) -> tuple[Harness, FakeCalendar]:
    source_ = next(s for s in real_config().sources.sources if s.id == "igdb")
    h.config = h.config.model_copy(
        update={
            "sources": h.config.sources.model_copy(
                update={"sources": [*h.config.sources.sources, source_]}
            )
        }
    )
    fake = FakeCalendar(
        entry("Halo", 12, 22, 90),
        entry("Fable", 12, 24),
        entry("Doom <3", 12, 27),
        entry("Far", 12, 28),
    )
    deps = h.deps

    def with_calendar() -> Pipeline:
        return Pipeline(replace(deps(), calendar=fake))

    h.pipeline = with_calendar  # type: ignore[method-assign]
    return h, fake


async def test_one_calendar_post_a_week_in_every_language_without_ai(
    c: tuple[Harness, FakeCalendar],
) -> None:
    h, fake = c
    with_languages(h, *h.config.languages.languages)
    await h.run()
    assert channel(h) == [] and fake.calls == 1  # Friday
    h.clock.current = MONDAY - timedelta(minutes=10)
    await h.run()
    assert channel(h) == []
    h.clock.current = MONDAY
    await h.run()
    posts = channel(h)
    assert len(posts) == 13 and h.ai is not None and h.ai.calls == []
    english = next(p for p in posts if p.startswith("🌐 English"))
    assert "📅 <b>Game releases this week</b>" in english
    assert (
        "• December 22 — Halo (PC, PS5)\n• December 24 — Fable (PC, PS5)\n"
        "• December 27 — Doom &lt;3 (PC, PS5)\n"
    ) in english and "Far" not in english
    assert ">IGDB</a>" in english
    persian = next(p for p in posts if "(fa)" in p)
    assert "بازی‌های این هفته" in persian and "• ۲۲ دسامبر — Halo (PC, PS5)" in persian
    assert {s for s, _ in (await queue(h)).values()} == {"sent"}
    for _ in range(3):
        await again(h, minutes=30)
    assert len(channel(h)) == 13
    h.clock.current = MONDAY + timedelta(days=7)
    fake.entries = [entry("Halo", 12, 29), entry("Fable", 12, 30), entry("Doom", 1, 3, year=2027)]
    await h.run()
    assert len(channel(h)) == 26  # the next week


async def test_a_game_with_another_date_in_our_news_is_left_out(
    c: tuple[Harness, FakeCalendar],
) -> None:
    h, _ = c
    assert h.ai is not None
    title = "Fable delayed to May 6, 2027"
    body = "Playground Games has delayed Fable to May 6, 2027 for PC and PS5."
    h.ai.drafts[title] = story(title, body, event_type="delay", release=on(5, 6, body))
    item = {"title": title, "link": f"{A}/x", "desc": body, "when": h.clock.now()}
    h.server.add(A, rss([item]))
    await again(h, minutes=5)
    assert len(channel(h)) == 1
    h.clock.current = MONDAY
    await h.run()
    assert len(channel(h)) == 1  # Halo and Doom alone are too few for a post
    text = await ask(h, "/releases")
    assert "۶ مهٔ ۲۰۲۷ — <b>Fable</b>" in text and "۲۲ دسامبر — Halo" in text
    game_text = await ask(h, "/game halo")
    assert "در تقویم IGDB" in game_text and "۲۲ دسامبر ۲۰۲۶" in game_text


async def test_a_broken_calendar_stops_nothing(c: tuple[Harness, FakeCalendar]) -> None:
    h, fake = c
    await h.run()
    assert len(await rows(h, CalendarRow)) == 4
    fake.broken = True
    h.clock.advance(hours=21)
    summary = await h.run()
    assert any("calendar" in e for e in summary.errors)
    assert len(await rows(h, CalendarRow)) == 4  # the last answer stays
    await again(h, minutes=15)
    assert fake.calls == 2  # not at every run
    fake.broken, fake.entries = False, []
    await again(h, minutes=61)
    assert fake.calls == 3 and len(await rows(h, CalendarRow)) == 4


async def test_the_weekly_post_can_be_switched_off(c: tuple[Harness, FakeCalendar]) -> None:
    h, _ = c
    off = h.config.pipeline.calendar.model_copy(update={"weekly_post": False})
    pipeline = h.config.pipeline.model_copy(update={"calendar": off})
    h.config = h.config.model_copy(update={"pipeline": pipeline})
    h.clock.current = MONDAY
    await h.run()
    assert channel(h) == [] and await rows(h, Translation) == []
    assert private(h) == []
    assert all(a.source_id != "igdb" for a in await rows(h, Article))


def test_offers_never_outlive_their_end() -> None:
    assert CFG.giveaways.min_hours_left > CFG.publish.max_article_age_hours
    assert json.loads(GIVEAWAYS)
