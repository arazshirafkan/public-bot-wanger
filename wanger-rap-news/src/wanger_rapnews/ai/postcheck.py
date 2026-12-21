"""Deterministic post-check of AI text against its source (spec §9, golden rule 2). Pure.

Everything checkable without AI: every number (dates included), month name, Latin-script name
or @handle and every quotation in the output must appear in the source. A quotation that is not
verbatim is allowed only when marked «ترجمهٔ نقل‌قول اصلی» (a translated quote). Persian names
cannot be found reliably without NER: Phase 2 compares ``extract_entities`` of both texts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from wanger_rapnews.processing.normalize import normalize

TRANSLATED_QUOTE_MARK = "ترجمهٔ نقل‌قول اصلی"
_NUMBER = re.compile(r"\d+(?:[.,/٫٬]\d+)*")
_QUOTE = re.compile(r"«([^»]{2,})»|\"([^\"]{2,})\"|“([^”]{2,})”")
_LATIN_NAME = re.compile(r"(?<![\w@])(?:@[A-Za-z0-9_]{3,}|[A-Z][A-Za-z0-9'’.-]{1,})")
_MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی",
    "بهمن", "اسفند", "ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن", "ژوئیه", "اوت", "سپتامبر",
    "اکتبر", "نوامبر", "دسامبر", "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
)  # fmt: skip
#: words that start a sentence in English and are not names
_COMMON = {"The", "A", "An", "In", "On", "At", "And", "But", "New", "Official", "Video", "Album"}
#: Phase 2 (translations): the same Gregorian month in Persian and English (with the usual
#: abbreviations), so «ژوئن» in a translation of "June" is not an invented date. A Persian
#: (solar) month in a translation of an English text has no equivalent: a converted date is a
#: computed fact, so it is still reported.
_MONTH_GROUPS = (
    ("ژانویه", "january", "jan"), ("فوریه", "february", "feb"), ("مارس", "march", "mar"),
    ("آوریل", "april", "apr"), ("مه", "may"), ("ژوئن", "june", "jun"),
    ("ژوئیه", "جولای", "july", "jul"), ("اوت", "آگوست", "august", "aug"),
    ("سپتامبر", "september", "sep", "sept"), ("اکتبر", "october", "oct"),
    ("نوامبر", "november", "nov"), ("دسامبر", "december", "dec"),
)  # fmt: skip
#: compared in the normalized form: normalize() turns «ئ» into «ی» and «آ» into «ا», so the raw
#: spelling of «ژوئن», «ژوئیه», «آوریل» or «آبان» never matched a normalized text (a Phase 1 bug
#: found in Phase 2: such an invented month was not reported)
_MONTH_FORMS = {normalize(m): m for m in _MONTHS}
_SAME_MONTH = {
    normalize(word): {normalize(w) for w in group} for group in _MONTH_GROUPS for word in group
}
#: «۱۲ هزار» is 12,000: an output number followed by one of these is also accepted multiplied
_MULTIPLIERS = {"هزار": 1_000, "میلیون": 1_000_000, "میلیارد": 1_000_000_000}
_SCALED = re.compile(r"(\d+(?:\.\d+)?)\s*(هزار|میلیون|میلیارد)")


@dataclass(frozen=True, slots=True)
class PostCheck:
    problems: list[str] = field(default_factory=list)
    translated_quotes: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


def _numbers(text: str) -> set[str]:
    normal = normalize(text)
    return {re.sub(r"[,٬]", "", n).replace("٫", ".") for n in _NUMBER.findall(normal)}


def _plain(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _scaled(text: str) -> dict[str, str]:
    """{number as written: the same number multiplied} for «۲٫۵ میلیون» → {"2.5": "2500000"}."""
    normal = normalize(text).replace("٫", ".")
    out: dict[str, str] = {}
    for number, word in _SCALED.findall(re.sub(r"[,٬]", "", normal)):
        out[number] = _plain(float(number) * _MULTIPLIERS[word])
    return out


def postcheck(source: str, output: str) -> PostCheck:
    problems: list[str] = []
    source_norm = normalize(source)
    source_numbers = _numbers(source)
    scaled = _scaled(output)
    for number in sorted(_numbers(output) - source_numbers):
        if scaled.get(number) in source_numbers:
            continue  # «۱۲ هزار» for "12,000"
        problems.append(f"number:{number}")
    source_words = set(re.findall(r"\w+", source_norm))
    output_words = set(re.findall(r"\w+", normalize(output)))
    for form, month in _MONTH_FORMS.items():
        if form in output_words and form not in source_words:
            if source_words & _SAME_MONTH.get(form, set()):
                continue  # the same month in the other language
            problems.append(f"date:{month}")
    for name in sorted(set(_LATIN_NAME.findall(output))):
        if name in _COMMON:
            continue
        if normalize(name.lstrip("@")) not in source_norm:
            problems.append(f"name:{name}")
    translated = 0
    for match in _QUOTE.finditer(output):
        quote = next(g for g in match.groups() if g)
        if normalize(quote) in source_norm:
            continue
        tail = output[match.end() : match.end() + 40]
        if TRANSLATED_QUOTE_MARK in tail:
            translated += 1
            continue
        problems.append(f"quote:{quote[:40]}")
    return PostCheck(problems=problems, translated_quotes=translated)
