"""Phase 3: one opportunity from several items, contradictions, changed deadlines, corrections."""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa

from tests.conftest import FUND_URL, Harness, make_config, rss, source, uncertain
from wanger_study.config.models import SourceConfig
from wanger_study.db.tables import Article, PublishedPost
from wanger_study.domain.deadlines import DeadlineReader
from wanger_study.domain.enums import PublishMode
from wanger_study.domain.normalize import title_key
from wanger_study.domain.opportunities import Match, OpportunityMatcher, Relation, compare
from wanger_study.domain.opportunities import same_round as round_of

OWNER = 111
BLOG_URL, TWIN_URL = "https://blog.example/rss", "https://twin.example/rss"
CONFIG = make_config()
READER = DeadlineReader(CONFIG.deadlines)
MATCHER = OpportunityMatcher(CONFIG)
OFFICIAL = "Applications open for the Rosalind Scholarship 2027"
REPORT = "Rosalind Scholarship 2027 for international students: how to apply"
TWIN = "Rosalind Scholarships 2027: call for applications"
JAN, FEB = "Application deadline: 31 January 2027.", "Application deadline: 28 February 2027."


# ------------------------------------------------------------------------------ rules


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (OFFICIAL, REPORT, Match.EQUAL),
        (OFFICIAL, "Deadline extended: Rosalind Scholarship", Match.EQUAL),
        (OFFICIAL, "فراخوان بورسیه Rosalind برای سال ۲۰۲۷", Match.EQUAL),
        (OFFICIAL, "Applications open for the Rosalind Fellowship 2027", None),  # another kind
        (OFFICIAL, "Applications open for the Rosalind Scholarship 2026", None),  # another year
        (OFFICIAL, "Applications open for the Curie Scholarship 2027", None),
        (OFFICIAL, "Rosalind Franklin Scholarship 2027", None),  # one word is not enough
        ("Example Marie Scholarship", "Example Marie Business Scholarship", Match.PARTIAL),
        ("Global Law Scholarship: women", "Global Law Scholarship: refugees", None),
        ("Fully funded master's scholarships", "Fully funded master's scholarships", None),
    ],
)
def test_the_name_decides(a: str, b: str, expected: Match | None) -> None:
    one, two = (MATCHER.identity(title_key(t), "scholarship") for t in (a, b))
    assert MATCHER.match(one, two) is expected
    assert MATCHER.match(two, one) is expected


def test_country_and_level_must_not_contradict() -> None:
    key = title_key(OFFICIAL)
    one = MATCHER.identity(key, "scholarship", ["GB"], ["master"])
    assert MATCHER.match(one, MATCHER.identity(key, "scholarship", [], [])) is Match.EQUAL
    assert MATCHER.match(one, MATCHER.identity(key, "scholarship", ["DE"], ["master"])) is None
    assert MATCHER.match(one, MATCHER.identity(key, "scholarship", ["GB"], ["phd"])) is None
    assert MATCHER.match(one, MATCHER.identity(key, "admission", ["GB"], ["master"])) is None


@pytest.mark.parametrize(
    ("new", "old", "expected"),
    [
        (JAN, JAN, Relation.SAME),
        (JAN, "Application deadline: 31 January 2027, 23:59 CET.", Relation.SAME),
        (
            "Application deadline: 31 January 2027, 17:00 GMT.",
            "Application deadline: 31 January 2027, 23:59 GMT.",
            Relation.DIFFERENT,
        ),
        (JAN, FEB, Relation.DIFFERENT),
        (f"{JAN} {FEB}", JAN, Relation.MORE),
        (JAN, f"{JAN} {FEB}", Relation.SAME),
        (JAN, "A new call.", Relation.UNKNOWN),
        (JAN, "Application deadline: 31 January.", Relation.UNKNOWN),
        (JAN, "Application deadline: 03/04/2027.", Relation.UNKNOWN),
    ],
)
def test_deadlines_are_compared_as_stated(new: str, old: str, expected: Relation) -> None:
    assert compare(READER.read("x", new), READER.read("x", old)) is expected


def test_a_yearly_call_is_another_round() -> None:
    a, b = READER.read("x", JAN), READER.read("x", "Application deadline: 31 October 2027.")
    assert not round_of(a, b, 150) and round_of(a, READER.read("x", FEB), 150)


# ------------------------------------------------------------------------------ the pipeline


def _sources() -> list[SourceConfig]:
    return [
        source("fund", FUND_URL, name="Rosalind Trust", source_type="official_scholarship"),
        source("twin", TWIN_URL, name="Example Council", source_type="official_scholarship"),
        source("blog", BLOG_URL, name="Some Blog", source_type="blog", country=None),
    ]


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config(_sources())
    harness.owner_id, harness.admin_ids = OWNER, frozenset({OWNER})
    for url in (FUND_URL, TWIN_URL, BLOG_URL):
        harness.server.add(url, rss([_item("Baseline news of the day", "", url + "/0")]))
    await harness.run()
    return harness


def _item(title: str, desc: str, link: str) -> dict[str, Any]:
    return {"title": title, "desc": desc, "link": link}


async def say(h: Harness, url: str, title: str, desc: str, entry: str = "1") -> None:
    """One source's feed now holds this entry; then a run."""
    host = url.rsplit("/", 1)[0]
    desc = f"Study in the United Kingdom. {desc}"
    h.server.add(url, rss([_item(title, desc, f"{host}/{entry}")]))
    h.clock.advance(minutes=30)
    summary = await h.run()
    assert summary.errors == []


async def rows(h: Harness) -> dict[str, Article]:
    async with h.repos() as repos:
        found = (await repos.session.scalars(sa.select(Article).order_by(Article.id))).all()
        return {f"{a.source_id}/{a.url.rsplit('/', 1)[-1]}": a for a in found}


async def tap(h: Harness, label: str, card: int = -1) -> None:
    keyboard = h.telegram.private()[card]["reply_markup"]["inline_keyboard"]
    data = next(b["callback_data"] for row in keyboard for b in row if label in b["text"])
    h.telegram.tap(data, OWNER)
    h.clock.advance(minutes=30)
    assert (await h.run()).errors == []


async def test_a_report_of_a_posted_opportunity_is_not_posted_again(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, BLOG_URL, REPORT, JAN)
    found = await rows(h)
    assert found["blog/1"].status == "duplicate"
    assert found["blog/1"].opportunity_id == found["fund/1"].opportunity_id is not None
    assert len(h.telegram.sent()) == 1 and h.telegram.private() == []


async def test_the_institution_replaces_a_waiting_report(h: Harness) -> None:
    await say(h, BLOG_URL, REPORT, JAN)
    assert len(h.telegram.private()) == 1 and h.telegram.sent() == []
    await say(h, FUND_URL, OFFICIAL, JAN)
    found = await rows(h)
    assert (found["blog/1"].status, found["blog/1"].duplicate_of_id) == (
        "duplicate",
        found["fund/1"].id,
    )
    assert [("رسمی" in p["text"], "Rosalind Trust" in p["text"]) for p in h.telegram.sent()] == [
        (True, True)
    ]
    await tap(h, "تأیید", 0)  # the old card decides nothing
    assert len(h.telegram.sent()) == 1


async def test_the_institution_confirms_a_posted_report(h: Harness) -> None:
    await say(h, BLOG_URL, REPORT, JAN)
    await tap(h, "تأیید")
    assert "وضعیت: گزارش اولیه" in h.telegram.sent()[0]["text"]
    await say(h, FUND_URL, OFFICIAL, JAN)
    confirmed = h.telegram.sent()[1]
    assert confirmed["text"].startswith("☑️ تأیید رسمی")
    assert confirmed["reply_parameters"]["message_id"] > 1000


async def test_a_report_confirmed_by_what_the_institution_said_before(h: Harness) -> None:
    """The institution's item was in its feed before the bot started: seen, never posted."""
    await say(h, FUND_URL, OFFICIAL, JAN)
    async with h.repos() as repos:  # as if it had been there at the first run
        await repos.session.execute(sa.delete(PublishedPost))
        await repos.session.execute(
            sa.update(Article).where(Article.source_id == "fund").values(status="baseline")
        )
        await repos.commit()
    await say(h, BLOG_URL, REPORT, JAN)
    card = h.telegram.private()[-1]["text"]
    assert "وضعیت: تأییدشده" in card and "Rosalind Trust (رسمی): همین ددلاین" in card


async def test_a_report_with_another_deadline_goes_to_the_owner(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, BLOG_URL, REPORT, FEB)
    row = (await rows(h))["blog/1"]
    assert row.status == "held" and (row.status_reason or "").startswith("deadline_conflict:#")
    card = h.telegram.private()[0]["text"]
    assert "ددلاینِ منبع دیگر فرق دارد" in card and "Rosalind Trust (رسمی): ددلاین دیگر" in card
    assert "گزارش اولیه" in card and len(h.telegram.sent()) == 1


async def test_two_institutions_that_disagree_both_wait(h: Harness) -> None:
    h.config = make_config(_sources(), max_posts_per_run=0)
    await say(h, FUND_URL, OFFICIAL, JAN)
    h.config = make_config(_sources())
    await say(h, TWIN_URL, TWIN, FEB)
    found = await rows(h)
    assert [found[k].status for k in ("fund/1", "twin/1")] == ["held", "held"]
    assert h.telegram.sent() == [] and len(h.telegram.private()) == 2


async def test_an_official_deadline_corrects_a_posted_report_after_approval(h: Harness) -> None:
    await say(h, BLOG_URL, REPORT, JAN)
    await tap(h, "تأیید")
    await say(h, FUND_URL, OFFICIAL, FEB)
    assert len(h.telegram.sent()) == 1
    assert "اصلاح ددلاین" in h.telegram.private()[-1]["text"]
    await tap(h, "تأیید")
    text = h.telegram.sent()[1]["text"]
    assert "پیش‌تر: ۳۱ ژانویه ۲۰۲۷" in text and "اکنون: ۲۸ فوریه ۲۰۲۷" in text
    assert h.telegram.sent()[1]["reply_parameters"]["allow_sending_without_reply"] is True


async def test_a_partial_name_with_the_same_deadline_is_only_a_hint(h: Harness) -> None:
    await say(h, FUND_URL, "Applications open: Rosalind Marie Scholarship 2027", JAN)
    await say(h, TWIN_URL, "Rosalind Marie Physics Scholarship 2027: apply now", JAN)
    found = await rows(h)
    assert (found["twin/1"].status_reason or "").startswith("maybe_same:#")
    assert found["twin/1"].opportunity_id != found["fund/1"].opportunity_id


async def test_several_changes_give_one_correction_each(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, FUND_URL, OFFICIAL, FEB)
    await say(h, FUND_URL, OFFICIAL, "Application deadline: 15 March 2027.")
    texts = [p["text"] for p in h.telegram.sent()]
    assert len(texts) == 3
    assert "پیش‌تر: ۲۸ فوریه ۲۰۲۷" in texts[2] and "اکنون: ۱۵ مارس ۲۰۲۷" in texts[2]


async def test_a_change_that_is_taken_back_before_sending_is_no_correction(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    h.telegram.write("/pause", OWNER)
    await say(h, FUND_URL, OFFICIAL, FEB)
    h.telegram.write("/resume", OWNER)
    await say(h, FUND_URL, OFFICIAL, JAN)
    assert len(h.telegram.sent()) == 1
    assert (await rows(h))["fund/1"].status == "published"


async def test_an_earlier_deadline_that_has_passed_is_still_corrected(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, FUND_URL, OFFICIAL, "Application deadline: 10 December 2026.")
    assert "مهلت گذشته است" in h.telegram.sent()[1]["text"]


async def test_an_unclear_new_deadline_waits_and_a_refusal_keeps_the_post(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, FUND_URL, OFFICIAL, "Application deadline: 03/04/2027.")
    assert len(h.telegram.sent()) == 1
    assert "ددلاینِ خبری که منتشر شده عوض شده" in h.telegram.private()[0]["text"]
    await tap(h, "ویرایش")
    assert (await rows(h))["fund/1"].status == "held"
    await tap(h, "رد", 0)
    assert (await rows(h))["fund/1"].status == "published" and len(h.telegram.sent()) == 1
    await say(h, FUND_URL, OFFICIAL, FEB)  # a later, clear change is still noticed
    assert "اکنون: ۲۸ فوریه ۲۰۲۷" in h.telegram.sent()[1]["text"]


async def test_a_correction_with_an_unknown_outcome_is_not_repeated(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    h.telegram.fail("sendMessage", uncertain())
    await say(h, FUND_URL, OFFICIAL, FEB)
    await say(h, FUND_URL, OFFICIAL, FEB)
    assert len(h.telegram.sent()) == 2


async def test_a_dry_run_does_not_use_up_a_correction(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    h.mode = PublishMode.DRY_RUN
    await say(h, FUND_URL, OFFICIAL, FEB)
    assert len(h.telegram.sent()) == 1 and "اصلاح ددلاین" in "".join(h.output)
    h.mode = PublishMode.TEST
    await say(h, FUND_URL, OFFICIAL, FEB)
    assert "اصلاح ددلاین" in h.telegram.sent()[1]["text"]


async def test_a_copy_from_another_institution_that_changes_is_shown(h: Harness) -> None:
    await say(h, FUND_URL, OFFICIAL, JAN)
    await say(h, TWIN_URL, TWIN, JAN)
    assert (await rows(h))["twin/1"].status == "duplicate"
    await say(h, TWIN_URL, TWIN, FEB)
    row = (await rows(h))["twin/1"]
    assert (row.status, row.reply_kind) == ("held", "deadline")
    assert len(h.telegram.sent()) == 1 and len(h.telegram.private()) == 1
