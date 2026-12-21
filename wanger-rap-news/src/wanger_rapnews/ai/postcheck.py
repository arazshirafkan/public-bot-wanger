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


@dataclass(frozen=True, slots=True)
class PostCheck:
    problems: list[str] = field(default_factory=list)
    translated_quotes: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


def _numbers(text: str) -> set[str]:
    normal = normalize(text)
    return {re.sub(r"[,٬]", "", n) for n in _NUMBER.findall(normal)}


def postcheck(source: str, output: str) -> PostCheck:
    problems: list[str] = []
    source_norm = normalize(source)
    source_numbers = _numbers(source)
    for number in sorted(_numbers(output) - source_numbers):
        problems.append(f"number:{number}")
    source_words = set(source_norm.split())
    output_words = set(normalize(output).split())
    for month in _MONTHS:
        if month in output_words and month not in source_words:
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
