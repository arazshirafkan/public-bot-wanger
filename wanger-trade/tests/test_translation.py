"""Rules for a translation (domain/translation.py) in each of the twelve languages."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from wanger_trade.config.loader import load_config
from wanger_trade.domain.finance_guard import FinanceGuard
from wanger_trade.domain.quantities import read
from wanger_trade.domain.translation import (
    TranslationRules,
    figure_in,
    figures_in,
    number_in,
    reason_fa,
)
from wanger_trade.formatting.edition import render_edition

from .conftest import ROOT

CONFIG = load_config(ROOT / "config", env={})
PACKS = CONFIG.languages.languages
FINANCE = FinanceGuard(CONFIG)
LANGUAGES = {"en", "ru", "ar", "zh", "uz", "es", "uk", "fr", "id", "de", "pt", "tr"}

BASE = (
    "فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد",
    "فدرال رزرو نرخ بهره را ۲۵ واحد پایه کاهش داد و به ۳٫۵۰ درصد رساند. "
    "بازار ۱٬۲۵۰ میلیارد دلار ارزش دارد.",
)
GOOD = {
    "en": ("Fed cuts rates by 25 basis points", "The Fed cut the rate by 25 basis points to 3.50%. The market is worth $1,250 billion."),
    "ru": ("ФРС снизила ставку на 25 базисных пунктов", "ФРС снизила ставку на 25 базисных пунктов до 3,50%. Объем рынка составляет 1 250 млрд долларов."),
    "ar": ("الفيدرالي يخفض الفائدة 25 نقطة أساس", "خفض الاحتياطي الفيدرالي الفائدة 25 نقطة أساس إلى 3.50%. وتبلغ قيمة السوق 1,250 مليار دولار."),
    "zh": ("美联储降息25个基点", "美联储降息25个基点，至3.50%。市场价值为1.25万亿美元。"),
    "uz": ("FRS stavkani 25 bazis punktga pasaytirdi", "FRS stavkani 25 bazis punktga pasaytirib, 3,50 foizga tushirdi. Bozor qiymati 1 250 milliard dollar va bu haqida xabar berildi."),
    "es": ("La Fed recorta los tipos en 25 puntos básicos", "La Fed redujo los tipos en 25 puntos básicos hasta el 3,50 %. El mercado vale 1.250 mil millones de dólares."),
    "uk": ("ФРС знизила ставку на 25 базисних пунктів", "ФРС знизила ставку на 25 базисних пунктів до 3,50%. Ринок оцінюється у 1 250 млрд доларів."),
    "fr": ("La Fed réduit ses taux de 25 points de base", "La Fed a réduit ses taux de 25 points de base à 3,50 %. Le marché vaut 1 250 milliards de dollars."),
    "id": ("The Fed memangkas suku bunga 25 basis poin", "The Fed memangkas suku bunga 25 basis poin menjadi 3,50 persen. Pasar ini bernilai 1.250 miliar dolar AS."),
    "de": ("Fed senkt die Zinsen um 25 Basispunkte", "Die Fed senkte den Zins um 25 Basispunkte auf 3,50 Prozent. Der Markt ist 1.250 Milliarden Dollar wert."),
    "pt": ("Fed corta os juros em 25 pontos-base", "O Fed cortou os juros em 25 pontos-base para 3,50%. O mercado vale 1.250 bilhões de dólares."),
    "tr": ("Fed faizi 25 baz puan indirdi", "Fed faizi 25 baz puan indirerek yüzde 3,50 seviyesine getirdi. Piyasa 1.250 milyar dolar değerinde ve bu bir ilk."),
}  # fmt: skip


def check(language: str, title: str, summary: str, base: tuple[str, str] = BASE) -> str:
    rules = TranslationRules(language, PACKS[language], CONFIG.languages.doubt_fa)
    return rules.check(base, title, summary, finance=FINANCE, max_growth=1.8)


def test_the_languages_are_those_of_the_spec() -> None:
    assert set(PACKS) == LANGUAGES == set(GOOD)
    channels = CONFIG.channels.channels
    assert not any(c.enabled for c in channels)  # ready, but off
    assert {c.language for c in channels} == LANGUAGES | {"fa"}
    assert {m for c in channels for m in c.markets} == {m.id for m in CONFIG.markets.markets}


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_a_faithful_translation_passes(language: str) -> None:
    assert check(language, *GOOD[language]) == ""


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_the_usual_mistakes_are_refused(language: str) -> None:
    title, summary = GOOD[language]
    comma = "," in (number_in(Decimal("1.5"), language))
    old, new = ("3,50", "3,75") if comma else ("3.50", "3.75")
    assert check(language, title, summary.replace(old, new)).startswith("new_number")
    # the English notation in a language that reads it as another number
    if comma and "1.250" in summary:
        assert check(language, title, summary.replace("1.250", "1,250")) != ""
    assert check(language, title.replace("25", "52"), summary).startswith("new_number")
    assert check(language, title, summary + f" {PACKS[language].forbidden[0]}").startswith(
        "forbidden"
    )
    assert check(language, title, summary + " https://x.example").startswith("markup")
    assert check(language, title, "").startswith("empty")
    assert check(language, title, summary * 12) == "too_long"
    # the text of another language is not this language
    other = "ru" if language != "ru" else "en"
    assert check(language, *GOOD[other]) != ""


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_a_possibility_stays_a_possibility(language: str) -> None:
    base = ("فدرال رزرو ممکن است نرخ بهره را ۲۵ واحد پایه کاهش دهد", BASE[1])
    assert check(language, *GOOD[language], base=base).startswith("certainty")


REVERSED = {
    "en": "Bitcoin falls 3%", "ru": "Биткоин упал на 3%", "ar": "البيتكوين يتراجع 3% في الأسواق أمس",
    "zh": "比特币下跌3%", "uz": "Bitkoin narxi 3 foizga pasaydi", "es": "El bitcoin cae un 3 %",
    "uk": "Біткоїн упав на 3% і є новина", "fr": "Le bitcoin chute de 3 %",
    "id": "Harga bitcoin turun 3 persen pada hari ini", "de": "Der Bitcoin fällt um 3 Prozent",
    "pt": "O bitcoin cai 3%", "tr": "Bitcoin yüzde 3 düştü ve bu bir ilk",
}  # fmt: skip


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_a_reversed_direction_is_refused(language: str) -> None:
    title = REVERSED[language]
    assert check(language, title, "", ("بیت‌کوین ۳ درصد افزایش یافت", "")).startswith("direction")
    assert check(language, title, "", ("بیت‌کوین ۳ درصد کاهش یافت", "")) == ""


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Inflation rises 0.3 percentage points", "unit"),
        ("Inflation rises 0.3", "unit"),
        ("Inflation rises", "missing_number"),
        ("Inflation -0.3% after it rises", "sign"),
        ("Inflation rises 0.3%", ""),
        ("Inflation is up +0.3%", ""),
    ],
)
def test_units_and_signs(title: str, reason: str) -> None:
    assert check("en", title, "", ("تورم ۰٫۳ درصد افزایش یافت", "")).split(":")[0] == reason


def test_a_written_minus_for_a_fall() -> None:
    assert check("de", "Die Inflation: -0,3 Prozent", "", ("تورم ۰٫۳ درصد کاهش یافت", "")) == ""


@pytest.mark.parametrize(
    ("language", "shown"),
    [("en", "1,250.5"), ("de", "1.250,5"), ("ru", "1\u00a0250,5"), ("fr", "1\u00a0250,5"),
     ("zh", "1,250.5"), ("tr", "1.250,5"), ("uz", "1\u00a0250,5")],
)  # fmt: skip
def test_numbers_are_written_as_they_are_read(language: str, shown: str) -> None:
    value = Decimal("1250.5")
    assert number_in(value, language) == shown
    (line,) = read(shown, language)
    assert value in line.quantities[0].values


def test_figures_without_an_ai() -> None:
    assert figure_in("۳٫۲ درصد", "de") == "3,2%" and figure_in("۳٫۲ درصد", "tr") == "%3,2"
    assert figure_in("-۰٫۳٪", "en") == "-0.3%" and figure_in("۲۲۷ هزار", "en") == "227,000"
    assert figure_in("۱٫۲ میلیارد دلار", "es") == "$1.200.000.000"
    assert figure_in("۲۲۷ هزار نفر", "en") is None and figure_in("۲۵ واحد پایه", "en") is None
    assert figures_in({"actual": "۳ درصد", "forecast": None, "previous": "۲٫۹ درصد"}, "en") == {
        "actual": "3%",
        "previous": "2.9%",
    }
    assert figures_in({"actual": "۳ درصد", "forecast": "۲۵ واحد پایه"}, "en") == {}


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_the_post_has_fixed_labels_and_disclaimer(language: str) -> None:
    pack = PACKS[language]

    def render(summary: str) -> str:
        return render_edition(
            pack, icon="🏦", title="T <b>", summary=summary, assets=["EUR/USD"],
            figures={"actual": "3%"}, when=datetime(2026, 12, 18, 14, 5, tzinfo=UTC),
            official=False, confirmed=True, sources=2, update=True, source_name="Wire",
            url="https://wire.example/1",
        )  # fmt: skip

    text = render("S")
    assert text.endswith(f"ℹ️ {pack.disclaimer}") and "T &lt;b&gt;" in text
    assert "14:05 UTC" in text and "#EURUSD" in text and "2" in pack.labels.confirmed.format(n=2)
    assert text.startswith("🔁 ") and '<a href="https://wire.example/1">Wire</a>' in text
    long = render("word " * 3000)
    assert len(long) <= 4096 and long.endswith(pack.disclaimer) and "Wire</a>" in long


def test_reasons_are_readable() -> None:
    assert reason_fa("new_number: 5 percent") == "عدد تازه (5 percent)"
