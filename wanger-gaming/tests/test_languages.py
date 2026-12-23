"""Reading and writing numbers and dates in 13 languages; what a translation may not do."""

from __future__ import annotations

import pytest

from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.languages import PartialDate, known_values
from wanger_gaming.domain.names import LocalName
from wanger_gaming.domain.translation import BaseText, check, reason_fa
from wanger_gaming.services.languages import Rules

from .conftest import make_config
from .samples import SOURCE_TITLE, SUMMARY, TRANSLATIONS

CONFIG = make_config()
RULES = Rules(CONFIG)
NAMES = ("Fable", "Playground Games", "PS5", "Xbox Series X|S", "PC")
BASE = BaseText(SOURCE_TITLE, SUMMARY, Certainty.OFFICIAL, NAMES)
LANGUAGES = list(TRANSLATIONS)


def values(language: str, text: str) -> set[str]:
    return known_values(RULES[language].quantities(text))


def verdict(
    language: str,
    title: str,
    summary: str,
    base: BaseText = BASE,
    names: tuple[LocalName, ...] = (),
) -> str:
    return check(
        base,
        title,
        summary,
        target=RULES[language],
        english=RULES["en"],
        cfg=CONFIG.pipeline.guard,
        local_names=names,
    )


# ------------------------------------------------------------------ numbers


@pytest.mark.parametrize(
    ("language", "text", "value"),
    [
        ("de", "1.250 Spieler", "1250"),
        ("en", "1.250 points", "1.25"),
        ("en", "1,250 players", "1250"),
        ("ru", "1 250 игроков", "1250"),
        ("ru", "1\u00a0250 игроков", "1250"),
        ("ru", "1,5 млрд рублей", "1500000000"),
        ("uk", "2,5 мільйона", "2500000"),
        ("fr", "1 250 joueurs", "1250"),
        ("de", "1,5 Milliarden Euro", "1500000000"),
        ("es", "2 mil millones", "2000000000"),
        ("pt", "3 milhões", "3000000"),
        ("tr", "1,5 milyon", "1500000"),
        ("id", "1,5 juta", "1500000"),
        ("uz", "3 million", "3000000"),
        ("zh", "12万人", "120000"),
        ("zh", "1.5亿美元", "150000000"),
        ("zh", "1亿2000万", "120000000"),
        ("fa", "۱٬۲۵۰ بازیکن", "1250"),
        ("fa", "۱٫۵ میلیارد دلار", "1500000000"),
        ("fa", "۳ میلیون", "3000000"),
        ("ar", "١٬٢٥٠ لاعب", "1250"),
        ("ar", "3 ملايين", "3000000"),
        ("en", "1.5 billion", "1500000000"),
        ("en", "$70 million", "70000000"),
    ],
)
def test_numbers_are_read_with_the_conventions_of_their_language(
    language: str, text: str, value: str
) -> None:
    assert value in values(language, text), values(language, text)


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("en", "25%"),
        ("fa", "۲۵٪"),
        ("fa", "۲۵ درصد"),
        ("ar", "٢٥٪"),
        ("ru", "25 %"),
        ("ru", "25 процентов"),
        ("tr", "%25"),
        ("uz", "25 foiz"),
        ("zh", "25%"),
        ("fr", "25 %"),
    ],
)
def test_percent(language: str, text: str) -> None:
    (quantity,) = RULES[language].quantities(text)
    assert quantity.percent and "25" in quantity.values


def test_dates_are_written_for_each_language() -> None:
    full = PartialDate(2027, 2, 18)
    written = {code: RULES[code].format_date(full) for code in CONFIG.languages.languages}
    assert written == {
        "fa": "۱۸ فوریهٔ ۲۰۲۷",
        "en": "February 18, 2027",
        "ru": "18 февраля 2027",
        "ar": "18 فبراير 2027",
        "zh": "2027年2月18日",
        "uz": "2027-yil 18-fevral",
        "es": "18 de febrero de 2027",
        "uk": "18 лютого 2027",
        "fr": "18 février 2027",
        "id": "18 Februari 2027",
        "de": "18. Februar 2027",
        "pt": "18 de fevereiro de 2027",
        "tr": "18 Şubat 2027",
    }
    assert RULES["en"].format_date(PartialDate(2027, quarter=2)) == "Q2 2027"
    assert RULES["en"].format_date(PartialDate(2027)) == "2027"


# ------------------------------------------------------------------ translations


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_good_translation_passes(language: str) -> None:
    assert verdict(language, *TRANSLATIONS[language]) == ""


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_new_number_is_rejected(language: str) -> None:
    title, summary = TRANSLATIONS[language]
    changed = summary.replace("25", "35").replace("۲۵", "۳۵")
    assert changed != summary
    assert verdict(language, title, changed).startswith("new_number")


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_changed_day_or_month_is_rejected(language: str) -> None:
    title, summary = TRANSLATIONS[language]
    day = summary.replace("18", "19").replace("۱۸", "۱۹")
    assert day != summary and verdict(language, title, day).startswith("new_number")
    cfg = RULES[language].cfg
    if language == "zh":
        month = summary.replace("年2月", "年3月")
    else:
        month = summary
        for february in (cfg.months[1], *(w.rstrip("*") for w in cfg.month_words[1])):
            month = month.replace(february, cfg.months[2])
    assert month != summary
    reason = verdict(language, title, month)
    assert reason.startswith(("changed_date", "new_number")), reason


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_missing_number_and_a_changed_name_are_rejected(language: str) -> None:
    title, summary = TRANSLATIONS[language]
    head = summary.replace("25", "").replace("۲۵", "")
    assert verdict(language, title, head).startswith("missing_number")
    renamed = summary.replace("Playground Games", "Lionhead")
    assert verdict(language, title, renamed).startswith("name_changed")


@pytest.mark.parametrize("language", LANGUAGES)
def test_an_untranslated_text_is_rejected(language: str) -> None:
    assert verdict(language, SOURCE_TITLE, SUMMARY).startswith("wrong_language")


RUMOR = BaseText(
    "Bloodborne remake is reportedly in development",
    "A remake of Bloodborne is reportedly in development, according to an insider. Sony has not "
    "commented.",
    Certainty.RUMOR,
    ("Bloodborne", "Sony"),
)
#: language → (keeps the doubt, states a fact)
RUMORS = {
    "fa": (
        ("شایعه: بازسازی Bloodborne در دست ساخت است", "گفته می‌شود بازسازی Bloodborne در حال ساخت است. Sony نظری نداده است."),
        ("بازسازی Bloodborne در دست ساخت است", "بازسازی Bloodborne در حال ساخت است. Sony نظری نداده است."),
    ),
    "ru": (
        ("По слухам, ремейк Bloodborne находится в разработке", "По слухам, ремейк Bloodborne находится в разработке. Sony не прокомментировала это."),
        ("Ремейк Bloodborne находится в разработке", "Ремейк Bloodborne находится в разработке. Sony не прокомментировала это."),
    ),
    "de": (
        ("Gerücht: Remake von Bloodborne ist in Arbeit", "Laut einem Insider ist angeblich ein Remake von Bloodborne in Arbeit. Sony hat sich nicht dazu geäußert."),
        ("Remake von Bloodborne ist in Arbeit", "Ein Remake von Bloodborne ist in Arbeit. Sony hat sich nicht dazu geäußert."),
    ),
    "zh": (
        ("传闻：《Bloodborne》重制版正在开发中", "据传《Bloodborne》重制版正在开发中。Sony 尚未置评。"),
        ("《Bloodborne》重制版正在开发中", "《Bloodborne》重制版正在开发中。Sony 尚未置评。"),
    ),
    "tr": (
        ("Söylenti: Bloodborne için yeniden yapım geliştiriliyor", "İddiaya göre Bloodborne için bir yeniden yapım geliştiriliyor. Sony bu konuda yorum yapmadı."),
        ("Bloodborne için yeniden yapım geliştiriliyor", "Bloodborne için bir yeniden yapım geliştiriliyor. Sony bu konuda yorum yapmadı."),
    ),
}  # fmt: skip


@pytest.mark.parametrize("language", list(RUMORS))
def test_a_translation_never_makes_a_rumour_certain(language: str) -> None:
    doubt, fact = RUMORS[language]
    assert verdict(language, *doubt, base=RUMOR) == ""
    assert verdict(language, *fact, base=RUMOR).startswith("certainty_raised")
    assert verdict(language, fact[0], doubt[1], base=RUMOR).startswith("certainty_raised")


def test_every_language_can_express_doubt() -> None:
    for code in CONFIG.languages.languages:
        assert CONFIG.languages.languages[code].hedges, code


def test_only_a_verified_local_name_replaces_the_official_one() -> None:
    title, summary = TRANSLATIONS["zh"]
    local = (title.replace("Fable", "神鬼寓言"), summary.replace("Fable", "神鬼寓言"))
    assert verdict("zh", *local).startswith("name_changed")
    known = (LocalName("Fable", (), "zh", "神鬼寓言"),)
    assert verdict("zh", *local, names=known) == ""


def test_links_are_rejected_and_reasons_are_persian() -> None:
    title, summary = TRANSLATIONS["de"]
    reason = verdict("de", title, summary + " https://evil.example/x")
    assert reason.startswith("forbidden_markup") and reason_fa(reason).startswith("لینک غیرمجاز")
