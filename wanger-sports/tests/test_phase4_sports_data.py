"""Phase 4: football-data.org parsing and adapter (mock transport, never the real API), result
posts and fixtures from the data, standings, and the cross-check of news scores."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from wanger_sports.adapters.sportsdata.football_data import (
    FootballDataProvider,
    SportsDataError,
    SportsDataRateLimited,
    SportsDataUnavailable,
)
from wanger_sports.config.models import SportsDataConfig
from wanger_sports.db.tables import Article, Match, PublishedPost
from wanger_sports.domain.enums import PublishMode, RunStatus
from wanger_sports.domain.matches import (
    FINISHED,
    SCHEDULED,
    KnownMatch,
    MatchData,
    StandingRow,
    cross_check,
    parse_fd_match,
    parse_fd_matches,
    parse_fd_standings,
)

from .conftest import (
    NOW,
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

KEY = "fd-secret-key-123"


def fd_match(
    mid: int,
    home: str,
    away: str,
    *,
    status: str = "FINISHED",
    score: tuple[int | None, int | None] = (2, 1),
    when: datetime = NOW - timedelta(hours=3),
    code: str = "PL",
) -> dict[str, Any]:
    return {
        "id": mid,
        "utcDate": when.isoformat().replace("+00:00", "Z"),
        "status": status,
        "matchday": 17,
        "stage": "REGULAR_SEASON",
        "competition": {"code": code, "name": "Premier League"},
        "season": {"startDate": "2026-08-15", "endDate": "2027-05-23"},
        "homeTeam": {"id": mid * 10, "name": f"{home} FC", "shortName": home, "tla": home[:3]},
        "awayTeam": {"id": mid * 10 + 1, "name": f"{away} FC", "shortName": away, "tla": away[:3]},
        "score": {
            "winner": "HOME_TEAM" if status == "FINISHED" else None,
            "fullTime": {"home": score[0], "away": score[1]},
        },
        "referees": [{"name": "Michael Oliver"}],
    }


STANDINGS = {
    "standings": [
        {
            "type": "TOTAL",
            "table": [
                {
                    "position": 1,
                    "team": {"id": 1, "name": "Arsenal FC", "shortName": "Arsenal"},
                    "playedGames": 17,
                    "won": 12,
                    "draw": 3,
                    "lost": 2,
                    "goalsFor": 35,
                    "goalsAgainst": 12,
                    "points": 39,
                },
                {"position": 2, "team": {"name": "broken"}},  # skipped, never guessed
            ],
        }
    ]
}


# ------------------------------------------------------------------ parsing


def test_parse_match_statuses_and_scores() -> None:
    done = parse_fd_match(fd_match(1, "Arsenal", "Chelsea"))
    assert done.status == FINISHED and done.score == "2-1" and done.winner == "home"
    assert done.season == "2026-2027" and done.referee == "Michael Oliver"
    later = parse_fd_match(fd_match(2, "A", "B", status="TIMED", score=(0, 0)))
    assert later.status == SCHEDULED and later.score is None  # no score before kick-off
    found, skipped = parse_fd_matches({"matches": [fd_match(1, "A", "B"), {"id": 5}]})
    assert len(found) == 1 and skipped == 1


def test_parse_standings_skips_broken_rows() -> None:
    rows = parse_fd_standings(STANDINGS)
    assert [r.position for r in rows] == [1] and rows[0].points == 39
    assert parse_fd_standings({}) == []


def known(home: str, away: str, h: int, a: int, mid: int = 1) -> KnownMatch:
    return KnownMatch(mid, frozenset({home}), frozenset({away}), h, a, home, away)


def test_cross_check() -> None:
    matches = [known("arsenal", "chelsea", 2, 1), known("inter", "milan", 0, 0, 2)]
    ok = cross_check("Arsenal beat Chelsea 2-1", ["2-1"], matches)
    assert ok is not None and ok.verdict == "confirmed"
    assert cross_check("Chelsea lose 1-2 to Arsenal", ["1-2"], matches).verdict == "confirmed"  # type: ignore[union-attr]
    bad = cross_check("Arsenal and Chelsea draw 2-2", ["2-2"], matches)
    assert bad is not None and bad.verdict == "mismatch" and bad.data_score == "2-1"
    assert cross_check("Arsenal beat Chelsea", [], matches) is None  # no score: no check
    assert cross_check("Liverpool beat Everton 2-1", ["2-1"], matches) is None
    two = [*matches, known("arsenal", "chelsea", 1, 1, 3)]
    assert cross_check("Arsenal beat Chelsea 2-1", ["2-1"], two) is None  # ambiguous


# ------------------------------------------------------------------ adapter


def provider(handler: Any, sleeps: list[float] | None = None) -> FootballDataProvider:
    async def sleep(s: float) -> None:
        (sleeps if sleeps is not None else []).append(s)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return FootballDataProvider(
        SecretStr(KEY), client, SportsDataConfig(), sleep=sleep, monotonic=lambda: 0.0
    )


async def test_adapter_sends_the_key_only_in_the_header_and_paces() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "standings" in request.url.path:
            return httpx.Response(200, json=STANDINGS)
        return httpx.Response(200, json={"matches": [fd_match(1, "Arsenal", "Chelsea")]})

    sleeps: list[float] = []
    fd = provider(handler, sleeps)
    found, _ = await fd.matches(date(2026, 12, 17), date(2026, 12, 19), ["PL", "CL"])
    rows = await fd.standings("PL")
    assert found[0].score == "2-1" and rows[0].team.short_name == "Arsenal"
    assert seen[0].headers["X-Auth-Token"] == KEY
    assert KEY not in str(seen[0].url) and seen[0].url.host == "api.football-data.org"
    assert seen[0].url.params["competitions"] == "PL,CL"
    assert sleeps == [pytest.approx(60 / 8)]  # the second request waits (8/min < 10/min)
    assert await fd.get_lineups("1") is None and await fd.get_statistics("1") is None


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, SportsDataRateLimited), (503, SportsDataUnavailable), (403, SportsDataError)],
)
async def test_adapter_errors(status: int, error: type[Exception]) -> None:
    fd = provider(lambda r: httpx.Response(status, json={"message": "no"}))
    with pytest.raises(error) as info:
        await fd.standings("PL")
    assert KEY not in str(info.value)


# ------------------------------------------------------------------ pipeline


@dataclass
class FakeData:
    name: str = "football-data"
    matches_list: list[dict[str, Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail: Exception | None = None

    async def matches(
        self, date_from: date, date_to: date, competitions: list[str]
    ) -> tuple[list[MatchData], int]:
        self.calls.append("matches")
        if self.fail is not None:
            raise self.fail
        return parse_fd_matches({"matches": self.matches_list})

    async def standings(self, competition: str) -> list[StandingRow]:
        self.calls.append(f"standings:{competition}")
        return parse_fd_standings(STANDINGS)


FEED = "https://a.example/rss"


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    server.add(FEED, rss([{"title": "Baseline item", "link": "https://a.example/0"}]))
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=make_config([source("src-a", FEED, sport="football", name="Agency A")]),
            clock=FakeClock(),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            ai=FakeAI(),
            sports_data=FakeData(
                matches_list=[
                    fd_match(1, "Arsenal", "Chelsea"),  # finished 3 h ago
                    fd_match(2, "Liverpool", "Everton", when=NOW - timedelta(days=2)),  # old
                    fd_match(3, "Inter", "Milan", status="TIMED", when=NOW + timedelta(hours=4),
                             code="SA"),
                ]
            ),
        )  # fmt: skip


def fake_data(h: Harness) -> FakeData:
    assert isinstance(h.sports_data, FakeData)
    return h.sports_data


def channel(h: Harness) -> list[str]:
    chat = h.chat.api_value if h.chat else ""
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == chat]


async def test_results_fixtures_and_standings_once(h: Harness) -> None:
    result = await h.run()
    assert result.status is RunStatus.OK, result.as_dict()
    assert result.data["matches"] == 3 and result.data["newly_finished"] == 2
    posts = channel(h)
    [res] = [p for p in posts if "نتیجهٔ نهایی" in p]
    assert "آرسنال ۲ - ۱ چلسی" in res  # glossary names, the provider's score
    assert "لیگ برتر انگلیس" in res and "football-data.org" in res
    assert not any("Liverpool" in p for p in posts)  # first seen 2 days late: old news
    [fixtures] = [p for p in posts if "بازی‌های امروز" in p]
    assert "Inter" in fixtures and "سری آ" in fixtures
    assert "۱۹:۳۰" in fixtures  # 16:00 UTC = 19:30 in Tehran
    assert fake_data(h).calls[:2] == ["matches", "standings:PL"]
    assert len([c for c in fake_data(h).calls if c.startswith("standings")]) == 3  # budget 4

    # never twice; the matches are not fetched again before their interval
    before = len(channel(h))
    h.clock.advance(minutes=10)
    await h.run()
    assert len(channel(h)) == before
    assert fake_data(h).calls.count("matches") == 1
    async with h.repos() as repos:
        posts_rows = (await repos.session.scalars(sa.select(PublishedPost))).all()
        rows = (await repos.session.scalars(sa.select(Match).order_by(Match.id))).all()
    keys = sorted(p.idempotency_key.rsplit(":", 1)[0] for p in posts_rows)
    assert keys == ["fixtures:2026-12-18", "result:football-data:1"]
    assert rows[0].result_posted_at is not None and rows[1].result_posted_at is None


async def test_standings_and_fixtures_commands(h: Harness) -> None:
    await h.run()
    h.telegram.updates = [
        {
            "update_id": i,
            "message": {
                "message_id": 10 + i,
                "date": 1,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "first_name": "O"},
                "text": text,
            },
        }
        for i, text in enumerate(["/standings PL", "/fixtures", "/standings XX"], start=1)
    ]
    h.clock.advance(minutes=10)
    await h.run()
    replies = [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]
    assert any("جدول لیگ برتر انگلیس" in r and "آرسنال" in r and "۳۹" in r for r in replies)
    assert any("بازی‌های امروز" in r and "Inter" in r for r in replies)
    assert any("جدولی برای XX ذخیره نشده" in r for r in replies)


async def test_provider_down_never_stops_the_news(h: Harness) -> None:
    fake_data(h).fail = SportsDataUnavailable("HTTP 503", 503)
    result = await h.run()
    assert result.status is RunStatus.OK
    assert result.data["stopped"] == "HTTP 503"
    assert result.sources["src-a"]["ok"] is True


async def test_dry_run_previews_and_records_nothing(h: Harness) -> None:
    h.mode = PublishMode.DRY_RUN
    await h.run()
    assert any("نتیجهٔ نهایی" in line for line in h.output)
    async with h.repos() as repos:
        assert (await repos.session.scalars(sa.select(PublishedPost))).all() == []


async def test_no_key_skips_the_stage(h: Harness) -> None:
    h.sports_data = None
    result = await h.run()
    assert result.data["skipped"] == "no_api_key"


async def test_a_news_score_against_the_data(h: Harness) -> None:
    await h.run()  # stores the finished Arsenal 2-1 Chelsea; the feed item is baseline
    h.server.add(
        FEED,
        rss(
            [
                {"title": "Arsenal and Chelsea draw 2-2 at the Emirates",
                 "link": "https://a.example/1"},
                {"title": "Chelsea beaten 1-2 by Arsenal in London derby",
                 "link": "https://a.example/2"},
            ]
        ),
    )  # fmt: skip
    h.clock.advance(minutes=15)
    await h.run()
    async with h.repos() as repos:
        rows = {a.title_original: a for a in (await repos.session.scalars(sa.select(Article)))}
    wrong = rows["Arsenal and Chelsea draw 2-2 at the Emirates"]
    assert wrong.status == "pending_review" and wrong.review_reason == "contradiction"
    assert (wrong.scores or {})["data_check"] == "mismatch"
    right = rows["Chelsea beaten 1-2 by Arsenal in London derby"]
    assert (right.scores or {})["data_check"] == "confirmed"
    assert (right.scores or {})["confidence"]["independent_sources"] == 2
    cards = [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]
    assert any("football-data.org" in c and "گزارش‌های متفاوت" in c for c in cards)


def test_config_competitions_exist_in_sports_yaml() -> None:
    config = make_config()
    data = config.pipeline.sports_data
    for code, comp in data.competitions.items():
        assert config.sports.competition(comp) is not None, code
    assert set(data.result_post_competitions) <= set(data.competitions)
    assert json.dumps(data.model_dump())  # serializable
