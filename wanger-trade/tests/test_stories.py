"""Story matching, independent sources and the comparison of figures: pure rules, no database."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from wanger_trade.domain import stories as st
from wanger_trade.domain.enums import EventType as E
from wanger_trade.domain.finance_guard import FinanceGuard
from wanger_trade.domain.markets import MarketClassifier

from .conftest import NOW, make_config

CONFIG = make_config()
CFG = CONFIG.pipeline.stories
READER = st.ReportReader(CONFIG, FinanceGuard(CONFIG))
CLASSIFIER = MarketClassifier(CONFIG)
COMPARER = st.Comparer(CFG)


def report(
    text: str,
    event: E,
    *,
    language: str = "en",
    group: str = "a",
    names: tuple[str, ...] = (),
    minutes: float = 0,
    official: bool = False,
) -> st.Report:
    return READER.read(
        text,
        language,
        event=event,
        source=group.title(),
        owner_group=group,
        reliability=80,
        official=official,
        at=NOW + timedelta(minutes=minutes),
        assets=CLASSIFIER.assets_in(text.split("\n")[0]),
        names=names,
    )


def same(a: st.Report, b: st.Report, *, named: bool = True) -> bool:
    view = st.StoryView(1, a.topic, a.at, a.head, a.facts)
    return st.best_story(b, [view], CFG, named=named) == 1


# ------------------------------------------------------------------ the same event?

DATA, RATE, MOVE = E.ECONOMIC_DATA, E.RATE_DECISION, E.PRICE_MOVE
SAME = [
    (DATA, "US consumer prices rise 0.3% in November", "US CPI up 0.3% in November"),
    (DATA, "US CPI rises 0.3% in November", "fa:شاخص قیمت مصرف‌کننده آمریکا در نوامبر ۰٫۳ درصد رشد کرد"),
    (RATE, "Fed cuts rates by 25 basis points", "Federal Reserve lowers its key rate a quarter point"),
    (RATE, "Fed cuts rates by 25 basis points", "fa:فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد"),
    (MOVE, "Bitcoin falls 6% below $80,000", "fa:بیت کوین ۶ درصد سقوط کرد"),
    (E.OPEC_SUPPLY, "OPEC+ agrees to raise oil output by 411,000 barrels a day",
     "fa:اوپک پلاس تولید نفت را روزانه ۴۱۱ هزار بشکه افزایش می‌دهد"),
]  # fmt: skip
DIFFERENT = [
    # another economy, indicator, month, institution, asset or direction
    (DATA, "US CPI rises 0.3% in November", "UK CPI rises 0.3% in November"),
    (DATA, "US CPI rises 0.3% in November", "US core CPI rises 0.3% in November"),
    (DATA, "US CPI rises 0.3% in November", "US PPI rises 0.3% in November"),
    (DATA, "US CPI rises 0.3% in November", "US CPI rises 0.3% in October"),
    (DATA, "Eurozone Q3 GDP grows 0.3%", "Spain Q3 GDP grows 0.3%, more than the euro area"),
    (DATA, "US CPI rises 0.3% in November", "US unemployment rate rises to 4.5%"),
    (RATE, "Fed cuts rates by 25 basis points", "ECB cuts rates by 25 basis points"),
    (MOVE, "Bitcoin falls 6%", "Ethereum falls 6%"),
    (MOVE, "Bitcoin falls 6%", "Bitcoin rises 6%"),
    # a forecast or a rumour is not the fact
    (RATE, "Fed cuts rates by 25 basis points", "Fed expected to cut rates by 25 basis points"),
    (E.MERGER_ACQUISITION, "Chevron buys Hess for $53 billion", "Chevron in talks to buy Hess for $53 billion"),
]  # fmt: skip


def two(event: E, a: str, b: str) -> tuple[st.Report, st.Report]:
    language = "fa" if b.startswith("fa:") else "en"
    return report(a, event), report(b.removeprefix("fa:"), event, language=language, group="b")


@pytest.mark.parametrize(("event", "a", "b"), SAME)
def test_the_same_event_meets_in_any_language(event: E, a: str, b: str) -> None:
    first, second = two(event, a, b)
    assert same(first, second) and same(second, first)
    assert same(first, second, named=False)  # enough before the AI too


@pytest.mark.parametrize(("event", "a", "b"), DIFFERENT)
def test_different_events_never_meet(event: E, a: str, b: str) -> None:
    first, second = two(event, a, b)
    assert not same(first, second) and not same(second, first)


def test_companies_and_people_tell_similar_headlines_apart() -> None:
    kind = E.LAWSUIT_ENFORCEMENT
    one = report("SEC charges Alpha Capital with fraud", kind, names=("Alpha Capital",))
    other = report(
        "SEC charges Beta Partners with fraud", kind, group="b", names=("Beta Partners",)
    )
    again = report(
        "SEC charges Alpha Capital in fraud case", kind, group="b", names=("Alpha Capital",)
    )
    assert not same(one, other) and same(one, again)
    assert not same(one, again, named=False)  # names are only known after the AI
    speech = E.CENTRAL_BANK_SPEECH
    waller = report("Fed's Waller says inflation is easing", speech, names=("Waller",))
    bowman = report("Fed's Bowman says inflation is easing", speech, names=("Bowman",))
    assert not same(waller, bowman)


def test_time_limits() -> None:
    first = report("Bitcoin falls 6%", MOVE)
    assert same(first, report("Bitcoin falls 6%", MOVE, minutes=60))
    assert not same(first, report("Bitcoin falls 6%", MOVE, minutes=180))  # another move
    cpi = report("US CPI rises 0.3%", DATA)
    assert same(cpi, report("US CPI rises 0.3%", DATA, minutes=180))
    assert not same(cpi, report("US CPI rises 0.3%", DATA, minutes=60 * 13))


def test_an_institutions_own_feed_speaks_for_it() -> None:
    wire = report("Fed cuts rates by 25 basis points", RATE)
    own = report("FOMC statement", RATE, group="federal-reserve", official=True)
    assert own.topic.institutions == {"fed"} and same(wire, own)
    # "us" and "sec" are words, "US" and "SEC" are not
    assert not report("Let us wait a sec", E.OTHER).topic.economies


# ------------------------------------------------------------------ independent sources


def test_independent_sources() -> None:
    a = report("Exchange Example hacked, $40 million stolen", E.HACK_EXPLOIT, group="a")
    b = report("Hackers take $40 million from Example", E.HACK_EXPLOIT, group="b")
    assert st.independent([a, b], CFG) == 2
    assert st.independent([a, b, replace(b, source="B2")], CFG) == 2  # one owner
    assert st.independent([a, replace(a, owner_group="c")], CFG) == 1  # an agency copy
    quoting = [
        report("Example hacked, Reuters reports", E.HACK_EXPLOIT, group="a"),
        report("به گزارش رویترز صرافی نمونه هک شد", E.HACK_EXPLOIT, group="b", language="fa"),
    ]
    assert st.independent(quoting, CFG) == 1  # both only repeat Reuters


# ------------------------------------------------------------------ contradictions

FA_CPI = "fa:تورم آمریکا در نوامبر ۰٫۴ درصد رشد کرد"
HACK = E.HACK_EXPLOIT
CONTRADICT = [
    (DATA, "US CPI rises 0.3% in November", "US CPI rises 0.4% in November", "figure"),
    (DATA, "US CPI rises 0.3% in November", FA_CPI, "figure"),
    (DATA, "US GDP grew 0.2%", "US GDP shrank 0.2%", "figure"),
    (DATA, "US CPI rises 0.3% vs 0.2% expected", "US CPI rises 0.3% vs 0.4% expected", "forecast"),
    (DATA, "Eurozone inflation 2.1% in November", "Eurozone inflation eases to 2.3% in November",
     "figure"),
    (HACK, "Example hacked, $40 million stolen", "Example hacked, $40 billion stolen", "figure"),
    (HACK, "Example hacked, $40 million stolen", "Example hacked, $70 million stolen", "figure"),
    (RATE, "Fed cuts interest rates", "Fed raises interest rates", "decision"),
    (RATE, "Fed cuts interest rates", "fa:فدرال رزرو نرخ بهره را ثابت نگه داشت", "decision"),
    (HACK, "Example hacked, funds stolen", "Example denies it was hacked", "denial"),
    (MOVE, "Bitcoin falls 6%", "Bitcoin falls 16%", "figure"),
]  # fmt: skip
AGREE = [
    (DATA, "US CPI rises 0.3% on the month", "US CPI rises 2.7% from a year earlier"),
    (HACK, "Example hacked, $1.19 billion stolen", "Example hacked, $1.2 billion stolen"),
    (HACK, "Example hacked, $40 million stolen", "Example hacked by thieves"),
    (MOVE, "Bitcoin falls 6% to $80,000", "Bitcoin drops 5% to $80,900"),  # another minute
    (RATE, "Fed cuts rates by 25 basis points", "Fed cuts rates to 3.75%"),
    (RATE, "Fed cuts rates to 3.50%-3.75%", "Fed cuts rates to 3.75%"),
    (DATA, "US CPI rises 0.3%\n\nCore prices rose 0.2%.", "US CPI: core up 0.2%\n\nCPI rose 0.3%."),
]


@pytest.mark.parametrize(("event", "a", "b", "field"), CONTRADICT)
def test_both_values_are_kept(event: E, a: str, b: str, field: str) -> None:
    first, second = two(event, a, b)
    found = COMPARER.compare(first, second, "crypto" if event is MOVE else None)
    assert [c.field for c in found] == [field]
    assert (found[0].a_source, found[0].b_source) == ("A", "B")
    assert found[0].a_value != found[0].b_value
    assert [c.field for c in COMPARER.compare(second, first, None)] == [field]


@pytest.mark.parametrize(("event", "a", "b"), AGREE)
def test_what_is_no_contradiction(event: E, a: str, b: str) -> None:
    first, second = two(event, a, b)
    assert COMPARER.compare(first, second, "crypto") == []


def test_an_unclear_difference_goes_to_the_owner() -> None:
    """0.3% on the month and 2.7% on the year may both be right: asked, not guessed."""
    first, second = two(DATA, "US CPI rises 0.3% in November", "US CPI rises 2.7% in November")
    assert COMPARER.compare(first, second, None)


def test_a_moving_price_is_not_compared_later() -> None:
    first = report("Bitcoin falls 6%", MOVE)
    later = report("Bitcoin falls 16%", MOVE, group="b", minutes=45)
    assert COMPARER.compare(first, later, "crypto") == []
    assert st.bigger_move(later, first, 5) and not st.bigger_move(first, later, 5)


def test_values_are_shown_as_the_source_gave_them() -> None:
    def shown(text: str, language: str = "en") -> str:
        return st.quantity_fa(report(text, HACK, language=language).head[0].quantity)

    assert shown("$40 million stolen") == "۴۰ میلیون دلار"
    assert shown("CPI at -0.25%") == "-۰٫۲۵ درصد"
    assert shown("a 25 basis point cut") == "۲۵ واحد پایه"
    assert shown("۱٫۵ میلیارد تومان", "fa") == "۱٫۵ میلیارد تومان"


def test_rounding() -> None:
    assert st.rounds_to(Decimal("1190000000"), Decimal("1200000000"))
    assert st.rounds_to(Decimal("80912"), Decimal("80900"))
    assert not st.rounds_to(Decimal("1240000000"), Decimal("1300000000"))
    assert not st.rounds_to(Decimal(40), Decimal(70))


# ------------------------------------------------------------------ claims


def test_evidence_is_the_same_figure_in_the_same_direction() -> None:
    claim = report("US retail sales rose 0.6% in November", DATA)
    assert st.supports(claim, report("خرده‌فروشی آمریکا ۰٫۶ درصد رشد کرد", DATA, language="fa"))
    assert not st.supports(claim, report("US retail sales fell 0.6%", DATA))
    assert not st.supports(claim, report("UK retail sales rose 0.6%", DATA))
    assert not st.supports(report("Retail sales surprised", DATA), claim)  # nothing to check
    status = st.claim_status
    assert status(1, denied=False, has_evidence=True, unverifiable=False) == st.REPORTED
    assert status(2, denied=False, has_evidence=True, unverifiable=False) == st.CONFIRMED
    assert status(3, denied=False, has_evidence=True, unverifiable=True) == st.REPORTED
    assert status(2, denied=True, has_evidence=True, unverifiable=False) == st.DENIED


def test_topic_survives_the_database() -> None:
    topic = report("US CPI rises 0.3% in November", DATA, names=("Someone",)).topic
    assert st.Topic.from_dict(topic.as_dict()) == topic
