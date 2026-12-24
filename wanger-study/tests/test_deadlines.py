"""Deadlines are read from the source's words only: nothing is guessed or completed."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from wanger_study.domain.deadlines import Deadline, DeadlineReader, DeadlineSet
from wanger_study.domain.enums import DeadlineStatus as S
from wanger_study.domain.jalali import to_jalali

from .conftest import NOW, make_config

READER = DeadlineReader(make_config().deadlines)


def read(*parts: str) -> DeadlineSet:
    return READER.read(*parts)


def only(*parts: str) -> Deadline:
    found = read(*parts)
    assert len(found.items) == 1, found
    return found.items[0]


# ------------------------------------------------------------------ one clear deadline


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("The application deadline is 31 January 2027.", date(2027, 1, 31)),
        ("Applications close on January 31st, 2027", date(2027, 1, 31)),
        ("Apply by 2027-01-31", date(2027, 1, 31)),
        ("(Application Deadline: 17.01.2027)", date(2027, 1, 17)),
        ("Deadline: 01/31/2027", date(2027, 1, 31)),  # 31 can only be the day
        ("Closing date: 5/5/2027", date(2027, 5, 5)),  # both readings are the same day
        ("Bewerbungsfrist: 15. Juli 2027", date(2027, 7, 15)),
        ("Scadenza: 15 luglio 2027", date(2027, 7, 15)),
        ("Son başvuru: 20 Şubat 2027", date(2027, 2, 20)),
        ("مهلت ثبت نام: ۱۵ ژانویهٔ ۲۰۲۷", date(2027, 1, 15)),
        ("You can apply until 1 March 2027", date(2027, 3, 1)),
        ("Applications are open from 4 August to 7 October 2027", date(2027, 10, 7)),
        ("5 May 2027 is the final deadline", date(2027, 5, 5)),
    ],
)
def test_a_clear_deadline(text: str, day: date) -> None:
    item = only(text)
    assert (item.status, item.date) == (S.EXACT, day)
    assert item.raw in text or "ژانویه" in item.raw


def test_a_date_with_another_role_is_not_a_deadline() -> None:
    for text in (
        "Applications open on 4 August 2027.",
        "The programme starts on 1 October 2027.",
        "Results will be announced on 5 May 2027.",
        "Apply before the deadline. Classes run 1 September 2027",
        "Published 12 December 2026",
    ):
        assert read(text).items == [], text


def test_a_date_without_a_role_is_reported() -> None:
    found = read("Scholarship for students, 15 March 2027")
    assert found.items == [] and found.unassigned == ["15 March 2027"]


# ------------------------------------------------------------------ several deadlines


def test_several_deadlines_in_one_text() -> None:
    found = read(
        "Applications open on 1 October 2026. The deadline for EU students is 15 July 2027 and "
        "the deadline for non-EU students is 31 March 2027. The programme starts on "
        "1 October 2027."
    )
    assert [d.date for d in found.exact] == [date(2027, 3, 31), date(2027, 7, 15)]
    assert found.unclear == [] and found.unassigned == []


def test_a_list_of_deadlines_under_a_header() -> None:
    found = read("Deadlines:\nRound 1: 10 January 2027\nRound 2: 10 March 2027")
    assert [d.date for d in found.exact] == [date(2027, 1, 10), date(2027, 3, 10)]


def test_headline_and_text_repeat_one_deadline() -> None:
    item = only("Apply by 31 January 2027", "The deadline is 31 January 2027, 23:59 CET.")
    assert (item.at_time, item.utc_offset) == (time(23, 59), 60)


def test_open_deadlines_survive_the_passed_ones() -> None:
    found = read("Deadline round 1: 1 December 2026. Deadline round 2: 1 March 2027.")
    assert not found.expired(NOW)
    assert [d.date for d in found.open(NOW)] == [date(2027, 3, 1)]


# ------------------------------------------------------------------ no year, ambiguous, broken


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Application deadline: 31 January", S.NO_YEAR),
        ("Apply by January 31st", S.NO_YEAR),
        ("Deadline: January 2027", S.NO_DAY),
        ("Application deadline: 03/04/2027", S.AMBIGUOUS),
        ("Application deadline: 03.04.2027", S.AMBIGUOUS),
        ("Application deadline: 31/01/27", S.AMBIGUOUS),  # a two-digit year
        ("Application deadline: 31 February 2027", S.INVALID),
        ("The deadline is tomorrow", S.UNREADABLE),
        ("مهلت ثبت نام: ۱۵ دی ۱۴۰۵", S.UNREADABLE),  # a Jalali date is never converted back
    ],
)
def test_unclear_deadlines_stay_unclear(text: str, status: S) -> None:
    found = read(text)
    assert [d.status for d in found.items] == [status]
    item = found.items[0]
    assert item.date is None and item.days_left(NOW) is None and item.at_utc is None
    assert found.unclear and not found.expired(NOW) and not found.open(NOW)


def test_the_missing_year_is_not_taken_from_elsewhere() -> None:
    found = read("Scholarship 2027", "The deadline is 31 January. Study starts in autumn 2027.")
    assert found.items[0].status is S.NO_YEAR and found.items[0].year is None


# ------------------------------------------------------------------ time and zone


@pytest.mark.parametrize(
    ("text", "clock", "offset", "at_utc"),
    [
        ("Deadline: 31 January 2027, 23:59 CET", time(23, 59), 60, "2027-01-31T22:59+00:00"),
        ("Deadline: 31 January 2027 at 5 pm GMT", time(17), 0, "2027-01-31T17:00+00:00"),
        ("Deadline: 31 July 2027, 17:00 UK time", time(17), 60, "2027-07-31T16:00+00:00"),
        ("Deadline: 31 January 2027, 17:00 UK time", time(17), 0, "2027-01-31T17:00+00:00"),
        ("Deadline: 1 March 2027 11:59 p.m. ET", time(23, 59), -300, "2027-03-02T04:59+00:00"),
        ("Deadline: 1 March 2027, 12:00 (UTC+3)", time(12), 180, "2027-03-01T09:00+00:00"),
        ("Deadline: 1 March 2027 23:59 AoE", time(23, 59), -720, "2027-03-02T11:59+00:00"),
        ("Scadenza: 15 luglio 2027, ore 13.00", time(13), None, None),
        ("Deadline: 1 March 2027, 17:00", time(17), None, None),
        ("Deadline: 1 March 2027, 17:00 local time", time(17), None, None),
        ("Deadline: 1 March 2027, 17:00 CST", time(17), None, None),  # US, China or Cuba?
        ("Deadline: 1 March 2027, midnight GMT", None, 0, None),  # which midnight?
    ],
)
def test_time_and_zone(
    text: str, clock: time | None, offset: int | None, at_utc: str | None
) -> None:
    item = only(text)
    assert (item.status, item.at_time, item.utc_offset) == (S.EXACT, clock, offset)
    assert item.at_utc == (datetime.fromisoformat(at_utc) if at_utc else None)


def test_the_zone_is_kept_as_written() -> None:
    assert only("Deadline: 1 March 2027, 17:00 local time").tz_text == "local time"
    assert only("Deadline: 1 March 2027, 17:00").tz_text is None


# ------------------------------------------------------------------ expired


def test_expired_opportunity() -> None:
    assert read("The application deadline was 1 December 2026.").expired(NOW)
    assert not read("The application deadline is 1 December 2027.").expired(NOW)


def test_expiry_uses_the_stated_time_and_zone() -> None:
    found = read("Deadline: 18 December 2026, 13:00 CET")  # 12:00 UTC = NOW
    assert found.expired(NOW)
    assert not found.expired(NOW - timedelta(minutes=1))


def test_without_a_zone_only_a_surely_open_deadline_counts_as_open() -> None:
    item = only("Deadline: 18 December 2026")
    assert not item.surely_open(NOW)  # already over in the first time zone
    assert not item.surely_over(NOW)
    assert item.surely_over(NOW + timedelta(days=1, hours=1))
    assert item.surely_open(datetime(2026, 12, 18, 9, tzinfo=UTC))


def test_days_left() -> None:
    assert only("Deadline: 31 January 2027").days_left(NOW) == 44
    assert only("Deadline: 18 December 2026").days_left(NOW) == 0


# ------------------------------------------------------------------ rolling


@pytest.mark.parametrize(
    "text",
    [
        "Rolling admission: apply at any time",
        "Applications are reviewed on a rolling basis.",
        "There is no deadline for this programme",
    ],
)
def test_rolling_admission(text: str) -> None:
    found = read(text)
    assert found.rolling and found.unclear == [] and not found.expired(NOW)
    assert all(d.date is None for d in found.items)


def test_rolling_with_a_final_date_keeps_both() -> None:
    found = read("Rolling admission until 30 June 2027; the final deadline is 30 June 2027.")
    assert found.rolling and [d.date for d in found.exact] == [date(2027, 6, 30)]


def test_not_rolling() -> None:
    assert not read("Applications are not accepted on a rolling basis.").rolling


# ------------------------------------------------------------------ signature, Jalali


def test_signature_changes_only_with_the_deadline() -> None:
    a = read("Deadline: 31 January 2027").signature
    assert a == read("Apply by January 31, 2027!").signature
    assert a != read("Deadline: 1 February 2027").signature
    assert a != read("Deadline: 31 January 2027, 17:00 GMT").signature
    assert read("No dates here").signature == ""


@pytest.mark.parametrize(
    ("day", "jalali"),
    [
        (date(2026, 3, 21), (1405, 1, 1)),
        (date(2027, 1, 17), (1405, 10, 27)),
        (date(2025, 3, 20), (1403, 12, 30)),  # a leap year
        (date(2027, 3, 20), (1405, 12, 29)),
    ],
)
def test_jalali(day: date, jalali: tuple[int, int, int]) -> None:
    assert to_jalali(day) == jalali
