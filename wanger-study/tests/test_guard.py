"""The guard: what it must stop, and what it must let through."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import make_config
from wanger_study.domain.draft import Draft
from wanger_study.domain.guard import GuardReport, StudyGuard

GUARD = StudyGuard(make_config())
SRC = """Fully funded master's scholarships for international students

The scholarship covers full tuition and a monthly stipend of 992 euros. Applicants must have a bachelor's degree. A minimum GPA of 3.0 and IELTS 6.5 or TOEFL 90 are needed. Citizens of Iran are not eligible. The programme lasts two years and starts on 1 October 2027. Up to 50 awards of $10,000 are available. The new rules may apply from January 2028. Applications are open to all nationalities except citizens of the EU. The office opens at 9:00."""
MONEY = "covers full tuition and a monthly stipend"
TESTS = "minimum GPA of 3.0 and IELTS 6.5"
IRAN = "Citizens of Iran are not eligible"
START = "starts on 1 October 2027"
AWARDS = "50 awards of $10,000"
RULES = "The new rules may apply"
OPEN = "open to all nationalities"


def check(
    text: str, evidence: str | None, source: str = SRC, language: str = "en", **options: Any
) -> set[str]:
    """The issues of one condition in an otherwise empty but valid draft."""
    first = source.split("\n", 1)[0]
    iran = [{"text": "شهروندان ایران واجد شرایط نیستند.", "evidence": [IRAN]}]
    summary = iran if source is SRC else [{"text": "خبر تازه است.", "evidence": [first]}]
    draft = Draft.model_validate(
        {
            "title": {"text": "خبر تازه", "evidence": [first]},
            "summary": summary,
            "conditions": [{"text": text, "evidence": [evidence] if evidence else []}],
        }
    )
    return {i.kind for i in GUARD.check(draft, source, language, **options).issues}


@pytest.mark.parametrize(
    ("text", "evidence"),
    [
        ("شهریهٔ کامل و ماهانه ۹۹۲ یورو کمک‌هزینه پرداخت می‌شود.", MONEY),
        ("حداقل معدل ۳ و آیلتس ۶٫۵ یا تافل ۹۰ لازم است.", TESTS),
        ("مدرک کارشناسی لازم است.", "bachelor's degree"),
        ("دوره دو سال است و از ۱ اکتبر ۲۰۲۷ شروع می‌شود.", START),
        ("دوره از اکتبر شروع می‌شود.", START),
        ("تا ۵۰ جایزهٔ ۱۰ هزار دلاری هست.", AWARDS),
        ("حداکثر ۵۰ جایزهٔ ۱۰٬۰۰۰ دلاری هست.", AWARDS),
        ("قوانین تازه ممکن است از ژانویهٔ ۲۰۲۸ اجرا شود.", RULES),
        ("همهٔ ملیت‌ها به‌جز شهروندان اتحادیهٔ اروپا می‌توانند درخواست بدهند.", OPEN),
        ("دفتر ساعت ۹:۰۰ باز می‌شود.", "opens at 9:00"),
    ],
)
def test_faithful_sentences_pass(text: str, evidence: str) -> None:
    assert check(text, evidence) == set()


@pytest.mark.parametrize(
    ("text", "evidence", "issue"),
    [
        ("ماهانه ۹۲۲ یورو پرداخت می‌شود.", MONEY, "number_not_in_source"),
        ("ماهانه ۹۹۲ دلار پرداخت می‌شود.", MONEY, "unit_changed"),
        ("ماهانه ۹۹۲ کمک‌هزینه پرداخت می‌شود.", MONEY, "unit_missing"),
        ("سالانه ۹۹۲ یورو پرداخت می‌شود.", MONEY, "not_in_source"),
        ("حداکثر ۵۰ جایزهٔ ۱۰٬۰۰۰ دلار آمریکا هست.", AWARDS, "unit_changed"),
        ("حداکثر ۵۰ جایزهٔ ۱۰ میلیون دلاری هست.", AWARDS, "number_not_in_source"),
        ("حداقل آیلتس ۹۰ یا تافل ۶٫۵ لازم است.", TESTS, "score_swapped"),
        ("معدل ۳ لازم است.", TESTS, "meaning_lost"),  # "minimum"
        ("ایرانی‌ها می‌توانند درخواست بدهند.", IRAN, "meaning_lost"),
        ("ایرانی‌ها می‌توانند درخواست بدهند.", "Iran are", "meaning_lost"),  # excerpt hides "not"
        ("افغان‌ها نمی‌توانند درخواست بدهند.", IRAN, "not_in_source"),
        ("همهٔ ملیت‌ها می‌توانند درخواست بدهند.", OPEN, "meaning_lost"),  # "except"
        ("دوره از ۱ اکتبر ۲۰۲۸ شروع می‌شود.", START, "date_not_in_source"),
        ("دوره از ۲ اکتبر شروع می‌شود.", START, "date_not_in_source"),
        ("دوره از نوامبر شروع می‌شود.", START, "date_not_in_source"),
        ("دوره از ۹ مهر ۱۴۰۶ شروع می‌شود.", START, "jalali_date"),
        ("دوره سه سال است.", START, "number_not_in_source"),
        ("قوانین تازه از ژانویهٔ ۲۰۲۸ اجرا می‌شود.", RULES, "meaning_lost"),  # "may"
        ("دفتر ساعت ۱۰:۰۰ باز می‌شود.", "opens at 9:00", "time_not_in_source"),
        ("هزینهٔ بیمه هم پرداخت می‌شود.", MONEY, "not_in_source"),
        ("مدرک دکتری لازم است.", "bachelor's degree", "not_in_source"),
        ("دانشگاه Oxford است.", "bachelor's degree", "name_not_in_source"),
        ("این دوره در هلند است.", "bachelor's degree", "name_not_in_source"),
        ("پذیرش تضمینی است.", "bachelor's degree", "forbidden_phrase"),
        ("به example.com یا https://x.example سر بزنید.", MONEY, "forbidden_markup"),
        ("A bachelor's degree is needed.", "bachelor's degree", "not_persian"),
        ("مدرک کارشناسی لازم است.", None, "without_evidence"),
        ("مدرک کارشناسی لازم است.", "a bachelor degree is required", "evidence_not_in_source"),
        ("مدرک کارشناسی لازم است.", "Applicants bachelor's degree", "evidence_not_in_source"),
        ("خیلی " * 100 + "خوب", "bachelor's degree", "too_long"),
    ],
)
def test_what_the_source_does_not_say_is_stopped(
    text: str, evidence: str | None, issue: str
) -> None:
    assert issue in check(text, evidence)


def test_continental_numbers() -> None:
    source = "Neues Stipendium\n\nDas Stipendium beträgt monatlich 1.200 Euro, dazu 99,50 Euro."
    evidence = "beträgt monatlich 1.200 Euro"
    assert check("ماهانه ۱٬۲۰۰ یورو پرداخت می‌شود.", evidence, source, "de") == set()
    assert check("ماهانه ۹۹٫۵ یورو پرداخت می‌شود.", evidence, source, "de") == set()
    assert "number_not_in_source" in check("ماهانه ۱٫۲ یورو است.", evidence, source, "de")


def test_an_ambiguous_date_is_never_interpreted() -> None:
    source = "New course\n\nThe course starts on 03/04/2027."
    for day in ("۳ آوریل ۲۰۲۷", "۴ مارس ۲۰۲۷"):
        assert "date_not_in_source" in check(
            f"دوره از {day} شروع می‌شود.", "starts on 03/04/2027", source
        )


def test_named_nationalities_may_not_be_left_out() -> None:
    source = "New grants\n\nApplicants need a degree. Afghan citizens cannot apply."
    assert "nationality_left_out" in check("مدرک لازم است.", "need a degree", source)


def test_what_the_bot_found_itself_is_a_basis() -> None:
    text, evidence = "این دورهٔ دکتری در هلند است.", "bachelor's degree"
    assert check(text, evidence, countries=["NL"], levels=["phd"]) <= {"not_in_source"}
    assert "name_not_in_source" not in check(text, evidence, countries=["NL"])


def test_the_owners_text_is_compared_without_evidence() -> None:
    draft = Draft.from_lines(
        "بورسیهٔ تازه\nایرانی‌ها واجد شرایط نیستند.\nپوشش مالی: ماهانه ۹۹۹ یورو\nشرط: آیلتس ۶٫۵"
    )
    assert draft is not None
    report = GUARD.check(draft, SRC, "en", by_human=True)
    assert [i.kind for i in report.issues] == ["number_not_in_source"]
    assert GuardReport.from_dict(report.as_dict()).issues == report.issues
    assert Draft.from_lines(draft.as_lines()) == draft
    assert Draft.from_lines("فقط تیتر") is None
