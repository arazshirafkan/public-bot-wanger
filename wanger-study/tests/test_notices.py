"""Phase 4: reminders, the calendar and the weekly report."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from tests.conftest import FUND_URL, Harness, make_config, rss, source, uncertain
from wanger_study.domain.enums import PublishMode
from wanger_study.domain.schedule import reminder_stage, weekly_slot

OWNER = 111
TITLE = "Applications open for the Rosalind Scholarship 2027"


@pytest.mark.parametrize(
    ("left", "stage"),
    [
        (31, None),
        (30, 30),
        (29, 30),
        (28, None),
        (8, None),
        (7, 7),
        (6, 7),
        (5, None),
        (1, 1),
        (2, None),
        (0, None),
        (-1, None),
    ],
)
def test_the_day_decides_the_reminder(left: int, stage: int | None) -> None:
    assert reminder_stage(left, [30, 7, 1], 1) == stage


def test_a_close_smaller_stage_is_not_swallowed() -> None:
    assert reminder_stage(1, [2, 1], 1) == 1 and reminder_stage(2, [2, 1], 1) == 2


def test_the_weekly_time_is_caught_up_only_for_a_while() -> None:
    friday = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    assert weekly_slot(friday, "fri", 18, 12) == friday
    assert weekly_slot(friday.replace(hour=17, minute=59), "fri", 18, 12) is None
    assert weekly_slot(friday.replace(day=19, hour=6), "fri", 18, 12) == friday
    assert weekly_slot(friday.replace(day=19, hour=7), "fri", 18, 12) is None


# ------------------------------------------------------------------------------ the pipeline


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config(
        [source("fund", FUND_URL, name="Rosalind Trust", source_type="official_scholarship")]
    )
    harness.owner_id, harness.admin_ids = OWNER, frozenset({OWNER})
    harness.server.add(FUND_URL, rss([_item("Baseline news of the day", "", 0)]))
    await harness.run()
    return harness


def _item(title: str, desc: str, n: int = 1) -> dict[str, Any]:
    return {"title": title, "desc": desc, "link": f"https://fund.example/{n}"}


async def say(h: Harness, date: str, title: str = TITLE, n: int = 1) -> None:
    h.server.add(FUND_URL, rss([_item(title, f"Application deadline: {date}.", n)]))
    h.clock.advance(minutes=30)
    await run(h)


async def run(h: Harness) -> None:
    summary = await h.run()
    assert summary.errors == []


async def at(h: Harness, month: int, day: int, hour: int = 12) -> None:
    h.clock.current = datetime(2027 if month < 12 else 2026, month, day, hour, tzinfo=UTC)
    await run(h)


def texts(h: Harness, start: str) -> list[str]:
    return [p["text"] for p in h.telegram.sent() if p["text"].startswith(start)]


REMINDER, CALENDAR, WEEKLY = "⏰ <b>یادآوری", "🗓", "🗞"


async def test_each_reminder_goes_out_once_in_reply_to_the_post(h: Harness) -> None:
    await say(h, "31 January 2027")
    for month, day in ((12, 31), (1, 1), (1, 1), (1, 10), (1, 24), (1, 25), (1, 30), (1, 31)):
        await at(h, month, day)
    found = texts(h, REMINDER)
    assert [t.split("\n")[0] for t in found] == [
        "⏰ <b>یادآوری ددلاین: ۳۰ روز مانده</b>",
        "⏰ <b>یادآوری ددلاین: ۷ روز مانده</b>",
        "⏰ <b>یادآوری ددلاین: ۱ روز مانده</b>",
    ]
    assert "۳۱ ژانویه ۲۰۲۷ (۱۱ بهمن ۱۴۰۵)" in found[0] and "پیش از اقدام" in found[0]
    replies = [p for p in h.telegram.sent() if p["text"].startswith(REMINDER)]
    assert {p["reply_parameters"]["message_id"] for p in replies} == {1001}


async def test_no_reminder_at_night_or_right_after_the_post(h: Harness) -> None:
    await say(h, "17 January 2027")  # 30 days left on the day it is posted
    await at(h, 1, 10, hour=1)
    assert texts(h, REMINDER) == []
    await at(h, 1, 10, hour=9)
    assert len(texts(h, REMINDER)) == 1


async def test_a_changed_deadline_moves_the_reminders(h: Harness) -> None:
    await say(h, "31 January 2027")
    await say(h, "28 February 2027")
    await at(h, 1, 24)
    assert texts(h, REMINDER) == []
    await at(h, 2, 21)
    assert "۲۸ فوریه ۲۰۲۷" in texts(h, REMINDER)[0]


async def test_a_doubtful_deadline_is_not_repeated(h: Harness) -> None:
    await say(h, "31 January 2027")
    await say(h, "03/04/2027")  # held: the owner has not decided
    await at(h, 1, 24)
    await at(h, 1, 25, hour=8)
    assert texts(h, REMINDER) == texts(h, CALENDAR) == []


async def test_a_reminder_with_an_unknown_outcome_is_not_repeated(h: Harness) -> None:
    await say(h, "31 January 2027")
    h.telegram.fail("sendMessage", uncertain())
    await at(h, 1, 24, hour=8)
    await at(h, 1, 24, hour=9)
    assert len(texts(h, REMINDER)) == 1


async def test_the_calendar_is_sorted_and_sent_once(h: Harness) -> None:
    await say(h, "28 February 2027")
    await say(h, "31 January 2027", "Applications open for the Curie Scholarship 2027", 2)
    await at(h, 12, 19, hour=7)
    await at(h, 12, 19, hour=8)
    (text,) = texts(h, CALENDAR)
    assert text.index("ژانویه ۲۰۲۷") < text.index("Curie") < text.index("فوریه ۲۰۲۷")
    assert text.index("فوریه ۲۰۲۷") < text.index("Rosalind")
    assert "https://t.me/c/1234567890/1001" in text and "🇬🇧" in text


async def test_an_empty_calendar_is_not_sent(h: Harness) -> None:
    await at(h, 12, 19, hour=7)
    assert h.telegram.sent() == []


async def test_the_weekly_report_and_the_owners_numbers(h: Harness) -> None:
    await say(h, "28 February 2027")
    await at(h, 12, 18, hour=15)
    (text,) = texts(h, WEEKLY)
    assert "🎓 بورسیه و فاند: ۱" in text and "Rosalind" in text
    (private,) = h.telegram.private()
    assert private["chat_id"] == OWNER and "منتشرشده: ۱" in private["text"]


async def test_pause_and_dry_run_send_nothing(h: Harness) -> None:
    await say(h, "31 January 2027")
    h.mode = PublishMode.DRY_RUN
    await at(h, 1, 24)
    assert texts(h, REMINDER) == [] and "یادآوری ددلاین" in "".join(h.output)
    h.mode = PublishMode.TEST
    h.telegram.write("/pause", OWNER)
    await at(h, 1, 24, hour=13)
    assert texts(h, REMINDER) == []
    h.telegram.write("/resume", OWNER)
    h.telegram.write("/calendar", OWNER)
    await at(h, 1, 24, hour=14)
    assert len(texts(h, REMINDER)) == 1
    assert h.telegram.private()[-1]["text"].startswith(CALENDAR)
