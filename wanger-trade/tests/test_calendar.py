"""The economic calendar: reading the official files, Tehran time, and the daily post."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from wanger_trade.config.loader import load_config
from wanger_trade.config.models import CalendarFile, CalendarSource
from wanger_trade.domain.calendar import (
    CalendarError,
    date_fa,
    fixed_events,
    jalali,
    of_day,
    parse,
    select,
)
from wanger_trade.domain.enums import PublishMode

from .conftest import (
    OWNER_ID,
    ROOT,
    FakeClock,
    FakeTelegram,
    FeedServer,
    Harness,
    first_feeds,
    make_config,
    not_sent,
    uncertain,
)

TEHRAN = ZoneInfo("Asia/Tehran")
CONFIG = load_config(ROOT / "config", env={}).calendar
BLS, BEA, FED, EUROSTAT, ONS = (
    next(s for s in CONFIG.sources if s.id == i) for i in ("bls", "bea", "fed", "eurostat", "ons")
)
ICS = """BEGIN:VCALENDAR\r
BEGIN:VEVENT\r
SUMMARY:Consumer Price\r
  Index\r
DTSTART;TZID=US-Eastern:{day}T083000\r
END:VEVENT\r
BEGIN:VEVENT\r
SUMMARY:Employment Situation\r
STATUS:CANCELLED\r
DTSTART;TZID=US-Eastern:{day}T083000\r
END:VEVENT\r
BEGIN:VEVENT\r
SUMMARY:Usual Weekly Earnings\\, all\r
DTSTART;TZID=US-Eastern:{until}T100000\r
END:VEVENT\r
END:VCALENDAR\r
"""


def ics(day: str, until: str = "20271230") -> bytes:
    return ICS.format(day=day, until=until).encode()


# ------------------------------------------------------------------------------- files


def test_ics_with_folded_lines_and_a_cancelled_event() -> None:
    raw = parse(BLS, ics("20270113"))
    assert [e.title for e in raw] == ["Consumer Price Index", "Usual Weekly Earnings, all"]
    assert raw[0].starts_at == datetime(2027, 1, 13, 13, 30, tzinfo=UTC)
    (event,) = select(BLS, raw, CONFIG.events)  # the owner's list only
    assert event.name_fa == "تورم مصرف‌کننده (CPI)" and event.important


def test_a_day_without_an_hour_stays_without_one() -> None:
    body = (
        b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Unemployment\nDTSTART;VALUE=DATE:20270107\n"
        b"END:VEVENT\nEND:VCALENDAR"
    )
    (raw,) = parse(EUROSTAT, body)
    assert (raw.day, raw.starts_at) == (date(2027, 1, 7), None)


def test_the_json_schedules() -> None:
    bea = {
        "Gross Domestic Product": {"release_dates": ["2027-01-28T13:30:00+00:00"]},
        "file_last_updated": "2026-12-01",
    }
    (gdp,) = parse(BEA, json.dumps(bea).encode())
    assert gdp.day == date(2027, 1, 28)
    fed = {
        "events": [
            {"title": "FOMC Minutes", "month": "2026-12", "days": "30", "time": "2:00 p.m."},
            {"title": "G.17 &amp; more", "month": "2027-01", "days": "8, 15", "time": "12:15 p.m."},
            {"title": "no month", "days": "1"},
        ]
    }
    raw = parse(FED, b"\xef\xbb\xbf" + json.dumps(fed).encode())
    assert [(e.title, e.day.day) for e in raw] == [
        ("FOMC Minutes", 30), ("G.17 & more", 8), ("G.17 & more", 15)
    ]  # fmt: skip
    assert raw[0].starts_at == datetime(2026, 12, 30, 19, tzinfo=UTC)
    assert raw[1].starts_at == datetime(2027, 1, 8, 17, 15, tzinfo=UTC)  # 12:15 p.m. is noon

    def release(title: str, **extra: Any) -> dict[str, Any]:
        info = {"title": title, "release_date": "2027-01-20T07:00:00.000Z", "finalised": True}
        return {"description": {**info, **extra}}

    ons = {
        "releases": [
            release("Consumer price inflation, UK: December 2026"),
            release("Consumer price inflation, UK: December 2026 time series"),
            release("UK Labour Market: January 2027", finalised=False),
            release("UK Labour Market: February 2027", cancelled=True),
        ]
    }
    events = select(ONS, parse(ONS, json.dumps(ons).encode()), CONFIG.events)
    assert [e.title for e in events] == ["Consumer price inflation, UK: December 2026"]


@pytest.mark.parametrize(
    ("source", "body"),
    [
        (BLS, b"<html>Access denied</html>"),
        (BLS, b"BEGIN:VCALENDAR\nEND:VCALENDAR"),
        (BLS, ics("20270113").replace(b"US-Eastern", b"Mars/Base")),
        (BEA, b"not json"),
        (BEA, b'{"GDP": {"release_dates": ["2027-01-28T13:30:00"]}}'),  # no zone: never guessed
        (FED, b'{"other": []}'),
        (ONS, b'{"releases": [{}]}'),
    ],
)
def test_a_broken_file_is_an_error_not_an_empty_day(source: CalendarSource, body: bytes) -> None:
    with pytest.raises(CalendarError):
        parse(source, body)


# ------------------------------------------------------------------------------- times


def fixed(name: str, first: date, last: date) -> list[str]:
    schedule = next(f for f in CONFIG.fixed if f.id == name)
    return [
        f"{e.starts_at.astimezone(TEHRAN):%m-%d %H:%M}"
        for e in fixed_events(schedule, first, last)
        if e.starts_at
    ]


def test_summer_time_in_the_us_and_in_europe_changes_on_other_days() -> None:
    # the U.S. changes on 14 March 2027, Europe on 28 March; Iran does not
    assert fixed("fomc", date(2027, 1, 1), date(2027, 4, 30)) == [
        "01-27 22:30", "03-17 21:30", "04-28 21:30"
    ]  # fmt: skip
    assert fixed("boe", date(2027, 3, 1), date(2027, 4, 30)) == ["03-18 15:30", "04-29 14:30"]
    assert fixed("ecb", date(2027, 3, 1), date(2027, 4, 30)) == ["03-18 16:45", "04-29 15:45"]


def test_weekly_release_with_a_moved_week() -> None:
    assert fixed("eia-weekly", date(2027, 1, 10), date(2027, 1, 31)) == [
        "01-13 19:00", "01-21 20:30", "01-27 19:00"
    ]  # fmt: skip
    # the window opens after the usual Wednesday but before the moved release
    assert fixed("eia-weekly", date(2027, 1, 21), date(2027, 1, 22)) == ["01-21 20:30"]
    assert fixed("eia-weekly", date(2028, 1, 13), date(2028, 2, 1)) == []  # after `until`


def test_an_evening_release_in_new_york_is_the_next_day_in_tehran() -> None:
    raw = parse(BLS, ics("20270113").replace(b"T083000", b"T180000"))
    events = select(BLS, raw, CONFIG.events)
    assert of_day(events, date(2027, 1, 13), TEHRAN) == []
    assert len(of_day(events, date(2027, 1, 14), TEHRAN)) == 1


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 12, 24), (1405, 10, 3)),
        (date(2027, 3, 20), (1405, 12, 29)),
        (date(2027, 3, 21), (1406, 1, 1)),
        (date(2025, 3, 20), (1403, 12, 30)),  # a leap year
        (date(2025, 3, 21), (1404, 1, 1)),
        (date(2024, 3, 20), (1403, 1, 1)),
        (date(2026, 9, 22), (1405, 6, 31)),
        (date(2026, 9, 23), (1405, 7, 1)),
    ],
)
def test_jalali(day: date, expected: tuple[int, int, int]) -> None:
    assert jalali(day) == expected


def test_date_fa() -> None:
    assert date_fa(date(2026, 12, 24)) == "پنجشنبه 3 دی 1405 (24 دسامبر 2026)"


# ------------------------------------------------------------------------------- the post

ICS_URL = BLS.url
MORNING = datetime(2027, 1, 13, 4, 5, tzinfo=UTC)  # 07:35 in Tehran


def only_bls(**changes: Any) -> CalendarFile:
    return CONFIG.model_copy(
        update={
            "sources": [BLS],
            "events": [r for r in CONFIG.events if r.source == "bls"],
            "fixed": [f for f in CONFIG.fixed if f.id == "eia-weekly"],
            **changes,
        }
    )


@pytest.fixture
async def h(engine: Any) -> AsyncIterator[Harness]:
    server = FeedServer()
    first_feeds(server)
    server.add(ICS_URL, ics("20270113"))
    async with server.client() as http:
        yield Harness(
            engine=engine,
            config=make_config().model_copy(update={"calendar": only_bls()}),
            clock=FakeClock(MORNING),
            server=server,
            telegram=FakeTelegram(),
            http=http,
            owner_id=OWNER_ID,
            admin_ids=frozenset({OWNER_ID}),
        )


def channel_posts(h: Harness) -> list[str]:
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == h.chat.api_value]


def reads(h: Harness) -> int:
    return sum(1 for r in h.server.requests if str(r.url) == ICS_URL)


async def test_the_post_goes_out_once_a_day(h: Harness) -> None:
    summary = await h.run()
    assert summary.calendar["post"] == "sent"
    (text,) = channel_posts(h)
    assert "📅 <b>رویدادهای امروز</b>\nچهارشنبه ۲۳ دی ۱۴۰۵ (۱۳ ژانویه ۲۰۲۷)" in text
    assert "۱۷:۰۰ 🇺🇸 <b>تورم مصرف‌کننده (CPI)</b>\n۱۹:۰۰ 🇺🇸 ذخایر هفتگی نفت آمریکا" in text
    assert "BLS</a>" in text and "EIA</a>" in text and "نه توصیهٔ مالی" in text
    assert "⚠️" not in text and "اشتغال" not in text  # the cancelled one
    h.clock.advance(minutes=15)
    assert (await h.run()).calendar["post"] == "already"
    assert len(channel_posts(h)) == 1 and reads(h) == 1  # and the file is not read again
    h.clock.advance(days=1)
    assert (await h.run()).calendar["post"] == "no_events"
    assert len(channel_posts(h)) == 1


async def test_only_in_the_morning_and_never_while_paused(h: Harness) -> None:
    h.clock.current = datetime(2027, 1, 13, 3, 55, tzinfo=UTC)  # 07:25
    assert (await h.run()).calendar["post"] == "outside_hours"
    h.clock.current = datetime(2027, 1, 13, 7, 30, tzinfo=UTC)  # 11:00
    assert (await h.run()).calendar["post"] == "outside_hours"
    h.clock.current = MORNING
    h.telegram.updates = [
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "o"},
                "text": "/pause",
            },
        }
    ]
    assert "post" not in (await h.run()).calendar
    assert channel_posts(h) == []


async def test_unknown_outcome_is_never_sent_again(h: Harness) -> None:
    h.telegram.fail("sendMessage", uncertain())
    assert (await h.run()).calendar["post"] == "uncertain"
    h.clock.advance(minutes=15)
    assert (await h.run()).calendar["post"] == "already"
    assert len(channel_posts(h)) == 1


async def test_a_definite_failure_is_tried_again(h: Harness) -> None:
    h.telegram.fail("sendMessage", not_sent(400, "Bad Request: something"))
    assert (await h.run()).calendar["post"] == "failed"
    h.clock.advance(minutes=15)
    assert (await h.run()).calendar["post"] == "sent"


async def test_a_schedule_that_ended_is_named_in_the_post_and_told_once(h: Harness) -> None:
    h.server.add(ICS_URL, ics("20261230", until="20261230"))
    await h.run()
    (text,) = channel_posts(h)
    assert "ذخایر هفتگی نفت" in text and "⚠️ برنامهٔ امروزِ BLS در دسترس نیست" in text
    owner = [p["text"] for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]
    assert len(owner) == 1 and "BLS" in owner[0]
    h.clock.advance(days=1)
    await h.run()
    assert len([p for p in h.telegram.sent() if p["chat_id"] == OWNER_ID]) == 1


async def test_a_failed_read_keeps_the_events_and_the_news_go_on(h: Harness) -> None:
    h.clock.advance(days=-1)
    await h.run()
    h.server.add(ICS_URL, b"<html>down</html>")
    h.clock.advance(days=1)
    summary = await h.run()
    assert summary.calendar["read"]["bls"]["ok"] is False
    assert summary.calendar["post"] == "sent" and summary.counters["sources_ok"] == 3
    assert "تورم مصرف‌کننده" in channel_posts(h)[-1]
    seen = reads(h)
    h.clock.advance(minutes=30)
    await h.run()
    assert reads(h) == seen  # tried again only after an hour
    h.clock.advance(minutes=31)
    await h.run()
    assert reads(h) == seen + 1


async def test_renamed_releases_are_an_error_and_a_moved_one_disappears(h: Harness) -> None:
    h.clock.advance(days=-1)
    await h.run()
    h.server.add(ICS_URL, ics("20270114"))  # moved by a day
    h.clock.advance(hours=13)
    await h.run()
    async with h.repos() as repos:
        events = await repos.calendar.between(date(2027, 1, 1), date(2027, 2, 1))
    assert [e.day for e in events] == [date(2027, 1, 14)]
    h.server.add(ICS_URL, ics("20270114").replace(b"Consumer Price", b"Other"))
    h.clock.advance(hours=13)
    assert "none of the expected" in (await h.run()).calendar["read"]["bls"]["error"]


async def test_robots_is_respected(h: Harness) -> None:
    h.robots = True
    h.server.add("https://www.bls.gov/robots.txt", b"User-agent: *\nDisallow: /schedule/\n")
    summary = await h.run()
    assert "robots" in summary.calendar["read"]["bls"]["error"] and reads(h) == 0


async def test_dry_run_prints_the_post(h: Harness) -> None:
    h.mode = PublishMode.DRY_RUN
    assert (await h.run()).calendar["post"] == "dry_run"
    assert h.telegram.sent() == [] and any("رویدادهای امروز" in o for o in h.output)


def test_the_config_catches_mistakes() -> None:
    data = CONFIG.model_dump(mode="json")
    for change in (
        {"post_until": "07:00"},
        {"events": [{"source": "nobody", "match": "x", "country": "US", "fa": "x"}]},
        {"fixed": [{**data["fixed"][0], "dates": []}]},
        {"fixed": [{**data["fixed"][3], "moved": {"2027-01-21": "2027-01-22 12:00"}}]},
    ):
        with pytest.raises(ValueError):
            CalendarFile.model_validate({**data, **change})
