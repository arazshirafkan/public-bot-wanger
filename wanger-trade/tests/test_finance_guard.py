"""The financial guard on hand-written drafts: what a wrong post would look like, and that a
faithful one passes."""

from __future__ import annotations

from typing import Any

import pytest

from wanger_trade.domain.finance_guard import FinanceGuard
from wanger_trade.domain.summary import SummaryDraft

from .conftest import make_config

GUARD = FinanceGuard(make_config())

RETAIL = (
    "US retail sales rise 0.6% in November\n\nRetail sales rose 0.6% in November, above the 0.4% "
    "forecast by economists, after a revised 0.2% decline in October. Sales reached $735.9 billion."
)
FED = (
    "Fed cuts rates by 25 basis points to 3.50%-3.75%\n\nThe Federal Reserve lowered its policy "
    "rate by a quarter of a percentage point. Three members voted against."
)
MIXED = (
    "Bitcoin rises 5% while ether falls 3%\n\nBitcoin rose 5% to $100,000 on Friday because of "
    "ETF inflows of $1.2 billion. Ether fell 3%."
)
MINUS = "Eurozone retail trade -0.3% m/m\n\nRetail trade changed by -0.3% in the euro area."
MAY = "SEC may approve spot solana ETF\n\nThe regulator may approve it in January."


def kinds(
    source: str, title: str, summary: str = "", language: str = "en", **fields: Any
) -> set[str]:
    draft = SummaryDraft(title=title, summary=summary, **fields)
    return {issue.kind for issue in GUARD.check(draft, source, language).issues}


# ------------------------------------------------------------------ faithful drafts pass


def test_faithful_drafts_pass() -> None:
    assert not kinds(
        RETAIL,
        "خرده‌فروشی آمریکا در نوامبر ۰٫۶ درصد رشد کرد",
        "فروش خرده‌فروشی در نوامبر ۰٫۶ درصد افزایش یافت که بالاتر از پیش‌بینی ۰٫۴ درصدی اقتصاددانان "
        "بود. این رقم در اکتبر ۰٫۲ درصد کاهش داشت. مجموع فروش به ۷۳۵٫۹ میلیارد دلار رسید.",
        figures={"actual": "۰٫۶٪", "forecast": "۰٫۴٪", "previous": "-۰٫۲٪"},
    )
    assert not kinds(
        FED,
        "فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد",
        "نرخ بهره به محدودهٔ ۳٫۵۰ تا ۳٫۷۵ درصد رسید. ۳ عضو مخالف بودند.",
    )
    assert not kinds(
        MIXED,
        "بیت‌کوین ۵ درصد رشد و اتریوم ۳ درصد افت کرد",
        "بیت‌کوین به دلیل ورود ۱٫۲ میلیارد دلار سرمایه به صندوق‌ها ۵ درصد بالا رفت.",
        causes=[{"text": "ورود سرمایه", "evidence": "because of ETF inflows of $1.2 billion"}],
    )
    assert not kinds(MAY, "احتمال تصویب صندوق سولانا از سوی کمیسیون بورس")


# ------------------------------------------------------------------ numbers


@pytest.mark.parametrize(
    ("source", "title", "kind"),
    [
        (RETAIL, "فروش به ۷۳۵٫۹ میلیون دلار رسید", "scale_changed"),
        (RETAIL, "فروش به ۷۳۵٫۹ تریلیون دلار رسید", "scale_changed"),
        (RETAIL, "فروش به ۷۴۰ میلیارد دلار رسید", "number_not_in_source"),
        (RETAIL, "فروش به ۷۳۵٫۹ میلیارد یورو رسید", "unit_changed"),
        (FED, "فدرال رزرو نرخ بهره را ۲۵ درصد کاهش داد", "unit_changed"),
        (FED, "فدرال رزرو نرخ بهره را ۲۵ واحد کاهش داد", "unit_changed"),
        (FED, "نرخ بهره: کاهش ۲۵", "unit_missing"),
        (RETAIL, "خرده‌فروشی آمریکا ۰٫۶ واحد درصد رشد کرد", "unit_changed"),
        # sign and direction
        (RETAIL, "خرده‌فروشی آمریکا ۰٫۶ درصد کاهش یافت", "direction_reversed"),
        (FED, "فدرال رزرو نرخ بهره را افزایش داد", "direction_reversed"),
        (MINUS, "تجارت خرده‌فروشی منطقهٔ یورو ۰٫۳ درصد شد", "sign_lost"),
        (MINUS, "تجارت خرده‌فروشی منطقهٔ یورو ۰٫۳ درصد رشد کرد", "direction_reversed"),
        (RETAIL, "تغییر خرده‌فروشی آمریکا -۰٫۶ درصد بود", "direction_reversed"),
        # roles, periods, assets
        (RETAIL, "خرده‌فروشی آمریکا ۰٫۴ درصد رشد کرد", "figure_role"),
        (RETAIL, "پیش‌بینی ۰٫۶ درصد رشد بود", "figure_role"),
        (RETAIL, "خرده‌فروشی آمریکا در اکتبر ۰٫۶ درصد رشد کرد", "period_changed"),
        (MIXED, "بیت‌کوین ۳ درصد افت کرد", "asset_swapped"),
        (MIXED, "سولانا ۵ درصد رشد کرد", "asset_not_in_source"),
        # certainty
        (MAY, "کمیسیون بورس صندوق سولانا را تصویب کرد", "certainty_raised"),
    ],
)
def test_a_changed_fact_is_caught(source: str, title: str, kind: str) -> None:
    assert kind in kinds(source, title)


def test_figures_of_the_data_line() -> None:
    title = "خرده‌فروشی آمریکا رشد کرد"
    ok = {"actual": "۰٫۶٪", "forecast": "۰٫۴٪", "previous": "-۰٫۲٪"}
    assert not kinds(RETAIL, title, figures=ok)
    assert "figure_role" in kinds(RETAIL, title, figures={**ok, "actual": "۰٫۴٪"})
    assert "sign_lost" in kinds(RETAIL, title, figures={**ok, "previous": "۰٫۲٪"})
    assert "number_not_in_source" in kinds(RETAIL, title, figures={**ok, "forecast": "۰٫۵٪"})
    assert "figure_format" in kinds(RETAIL, title, figures={**ok, "actual": "خوب"})
    assert "figure_format" in kinds(RETAIL, title, figures={**ok, "actual": "۰٫۶٪ @channel"})


# ------------------------------------------------------------------ words


def test_an_invented_cause_is_caught() -> None:
    title = "خرده‌فروشی آمریکا به دلیل تخفیف‌ها رشد کرد"
    assert "cause_not_in_source" in kinds(RETAIL, title)
    # a cause the source states needs the source's words; made-up evidence does not count
    cause = "بیت‌کوین به دلیل تنش‌های سیاسی ۵ درصد رشد کرد"
    assert "cause_without_evidence" in kinds(MIXED, cause)
    fake = [{"text": "تنش", "evidence": "because of political tensions in the region"}]
    assert "cause_without_evidence" in kinds(MIXED, cause, causes=fake)


@pytest.mark.parametrize(
    "text", ["الان بخرید", "سود تضمینی برای همه", "سیگنال خرید بیت‌کوین", "حد ضرر ۹۰ هزار دلار"]
)
def test_signal_wording_is_forbidden_even_when_the_source_has_it(text: str) -> None:
    source = f"{MIXED}\nBuy now! Guaranteed profit. Stop loss 90,000 dollars."
    assert "forbidden_phrase" in kinds(source, "بیت‌کوین ۵ درصد رشد کرد", text)


def test_accusations_and_opinions() -> None:
    assert "allegation_added" in kinds(MIXED, "کلاهبرداری در بازار بیت‌کوین")
    opinion = "Analyst Jane Roe expects gold to rise\n\nJane Roe of Example Bank expects gains."
    title = "انتظار افزایش قیمت طلا"
    assert "opinion_without_speaker" in kinds(opinion, title, event_type="analyst_opinion")
    named = {"fa": "جین رو", "original": "Jane Roe", "type": "person"}
    assert "opinion_without_speaker" not in kinds(
        opinion, f"جین رو {title} دارد", event_type="analyst_opinion", entities=[named]
    )


def test_numbers_are_read_in_the_language_of_the_source() -> None:
    german = "Umsatz steigt auf 1.250 Millionen Euro\n\nDer Umsatz stieg auf 1.250 Millionen Euro."
    assert not kinds(german, "فروش به ۱٫۲۵ میلیارد یورو رسید", language="de")
    assert "scale_changed" in kinds(german, "فروش به ۱٫۲۵ میلیون یورو رسید", language="de")
    russian = "Выручка выросла до 1 250 млн рублей"
    assert "scale_changed" in kinds(russian, "درآمد به ۱۲۵۰ میلیارد روبل رسید", language="ru")
    chinese = "成交额为12.5亿美元"
    assert not kinds(chinese, "ارزش معاملات ۱٫۲۵ میلیارد دلار بود", language="zh")
    assert "language_unsupported" in kinds("Something 1.250", "چیزی ۱۲۵۰ شد", language="xx")


# ------------------------------------------------------------------ wording met in the live feeds

CONSTRUCTION = (
    "Production in construction down by 0.4% in the euro area\n\nIn October 2026, compared with "
    "September 2026, production in construction decreased by 0.4% in the euro area. In September "
    "2026, production in construction grew by 0.6%. In June 2026, it grew by 0.9%."
)
HOMES = "US November new home sales 562K vs 650K expected\n\nPrior was 701K (revised to 632K)"
GDP = "Canada October GDP +0.2% vs +0.2% expected\n\nPrior was -0.3% (unrevised)"


def test_real_release_styles_pass() -> None:
    assert not kinds(
        CONSTRUCTION,
        "تولید ساختمان منطقهٔ یورو ۰٫۴ درصد کم شد",
        "این شاخص در سپتامبر ۰٫۶ درصد رشد کرده بود.",
        figures={"actual": "-۰٫۴٪", "previous": "۰٫۶٪"},
    )
    assert not kinds(
        HOMES,
        "فروش خانه‌های نوساز آمریکا به ۵۶۲ هزار واحد رسید",
        "پیش‌بینی ۶۵۰ هزار واحد بود. رقم قبلی از ۷۰۱ هزار به ۶۳۲ هزار واحد بازنگری شد.",
        figures={"actual": "۵۶۲ هزار", "forecast": "۶۵۰ هزار", "previous": "۷۰۱ هزار"},
    )
    assert not kinds(
        GDP, "تولید ناخالص داخلی کانادا ۰٫۲ درصد رشد کرد", "رقم قبلی منفی ۰٫۳ درصد بود."
    )
    beat = "Eurozone retail trade rises 0.4%, more than expected"
    assert not kinds(beat, "تجارت خرده‌فروشی منطقهٔ یورو ۰٫۴ درصد رشد کرد")
    payrolls = "Nov. payroll employment (-6,000) essentially unchanged"
    assert not kinds(payrolls, "اشتغال غیرکشاورزی آمریکا ۶ هزار نفر کاهش داشت")
    trade = "Euro area trade in goods deficit €18.3 bn"
    assert not kinds(trade, "کسری ۱۸٫۳ میلیارد یورویی تجارت کالای منطقهٔ یورو")


def test_real_release_styles_with_a_mistake() -> None:
    title = "تولید ساختمان منطقهٔ یورو کم شد"
    # June is not the month before October
    assert "figure_role" in kinds(
        CONSTRUCTION, title, figures={"actual": "-۰٫۴٪", "previous": "۰٫۹٪"}
    )
    assert "sign_lost" in kinds(GDP, "رقم قبلی تولید ناخالص داخلی کانادا ۰٫۳ درصد بود")
    assert "direction_reversed" in kinds(GDP, "تولید ناخالص داخلی کانادا منفی ۰٫۲ درصد شد")
    trade = "Euro area trade in goods deficit €18.3 bn"
    assert "term_reversed" in kinds(trade, "مازاد ۱۸٫۳ میلیارد یورویی تجارت منطقهٔ یورو")
    inflation = "Inflation eases to 1.9% from 2.1%"
    assert "figure_role" in kinds(inflation, "تورم از ۱٫۹ درصد به ۲٫۱ درصد کاهش یافت")
