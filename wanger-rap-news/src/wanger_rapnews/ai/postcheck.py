"""Deterministic post-check of AI text against its source (spec §9, golden rule 2). Pure.

Everything checkable without AI: every number (dates included), month name, Latin-script name
or @handle and every quotation in the output must appear in the source. A quotation that is not
verbatim is allowed only when marked «ترجمهٔ نقل‌قول اصلی» (a translated quote). Persian names
cannot be found reliably without NER: Phase 2 compares ``extract_entities`` of both texts.

Phase 2 (D-26, the Russian channel): the quote mark is the channel language's own
(«перевод оригинальной цитаты»), Russian month names are checked like the others, and numbers
are read the way each text's language writes them — «2,5 млн» is 2.5 million and «1 500» is
1500 in Russian, while "1,500" is 1500 in English — so a correct Russian summary is not sent to
review, and a wrong number still is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from wanger_rapnews.processing.normalize import normalize

TRANSLATED_QUOTE_MARK = "ترجمهٔ نقل‌قول اصلی"
_NUMBER = re.compile(r"\d+(?:[.,/٫٬]\d+)*")
_QUOTE = re.compile(r"«([^»]{2,})»|\"([^\"]{2,})\"|“([^”]{2,})”")
_LATIN_NAME = re.compile(r"(?<![\w@])(?:@[A-Za-z0-9_]{3,}|[A-Z][A-Za-z0-9'’.-]{1,})")
_MONTHS: tuple[str, ...] = (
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
_MONTH_GROUPS_FA_EN = (
    ("ژانویه", "january", "jan"), ("فوریه", "february", "feb"), ("مارس", "march", "mar"),
    ("آوریل", "april", "apr"), ("مه", "may"), ("ژوئن", "june", "jun"),
    ("ژوئیه", "جولای", "july", "jul"), ("اوت", "آگوست", "august", "aug"),
    ("سپتامبر", "september", "sep", "sept"), ("اکتبر", "october", "oct"),
    ("نوامبر", "november", "nov"), ("دسامبر", "december", "dec"),
)  # fmt: skip
#: Phase 2 (D-26): Russian months in the forms news use — «июнь», «15 июня», «в июне»
_MONTHS_RU = (
    ("январь", "января", "январе"), ("февраль", "февраля", "феврале"),
    ("март", "марта", "марте"), ("апрель", "апреля", "апреле"), ("май", "мая", "мае"),
    ("июнь", "июня", "июне"), ("июль", "июля", "июле"), ("август", "августа", "августе"),
    ("сентябрь", "сентября", "сентябре"), ("октябрь", "октября", "октябре"),
    ("ноябрь", "ноября", "ноябре"), ("декабрь", "декабря", "декабре"),
)  # fmt: skip
_MONTH_GROUPS = tuple(a + b for a, b in zip(_MONTH_GROUPS_FA_EN, _MONTHS_RU, strict=True))
_MONTHS = _MONTHS + tuple(form for group in _MONTHS_RU for form in group)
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
#: Phase 2 (D-26): «12 тысяч», «2,5 млн», «3 млрд» (normalized: lower case, ё = е)
_SCALED_RU = re.compile(
    r"(\d+(?:\.\d+)?)\s*(тыс|тысяч[аиу]?|млн|миллион(?:а|ов)?|млрд|миллиард(?:а|ов)?)\b"
)
#: languages that write 2,5 for two and a half and 1 500 for fifteen hundred
DECIMAL_COMMA = frozenset({"ru", "uk", "be", "kk", "sr"})
_SPACE_GROUPED = re.compile(r"(?<![\d.,])\d{1,3}(?: \d{3})+(?![\d])")
_DECIMAL_COMMA_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


@dataclass(frozen=True, slots=True)
class PostCheck:
    problems: list[str] = field(default_factory=list)
    translated_quotes: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


def _numbers(text: str, language: str | None = None) -> set[str]:
    normal = normalize(text)
    if language in DECIMAL_COMMA:
        normal = _SPACE_GROUPED.sub(lambda m: m.group(0).replace(" ", ""), normal)
        return {_canonical(n.replace(",", ".")) for n in _DECIMAL_COMMA_NUMBER.findall(normal)}
    return {re.sub(r"[,٬]", "", n).replace("٫", ".") for n in _NUMBER.findall(normal)}


def _canonical(number: str) -> str:
    """ "2.50" and "2.5" are the same number; "007" stays as written (a code, not a value)."""
    if "." in number:
        whole, _, fraction = number.partition(".")
        fraction = fraction.rstrip("0")
        return f"{whole}.{fraction}" if fraction else whole
    return number


def _plain(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def _scaled(text: str, language: str | None = None) -> dict[str, str]:
    """{number as written: the same number multiplied} for «۲٫۵ میلیون» → {"2.5": "2500000"}
    (and «2,5 млн» in Russian)."""
    normal = normalize(text).replace("٫", ".")
    out: dict[str, str] = {}
    if language in DECIMAL_COMMA:
        joined = _SPACE_GROUPED.sub(lambda m: m.group(0).replace(" ", ""), normal)
        for number, word in _SCALED_RU.findall(re.sub(r"(?<=\d),(?=\d)", ".", joined)):
            out[_canonical(number)] = _plain(float(number) * _ru_factor(word))
        return out
    for number, word in _SCALED.findall(re.sub(r"[,٬]", "", normal)):
        out[number] = _plain(float(number) * _MULTIPLIERS[word])
    return out


def _ru_factor(word: str) -> int:
    if word.startswith("тыс"):
        return 1_000
    if word.startswith(("млн", "миллион")):
        return 1_000_000
    return 1_000_000_000  # млрд, миллиард


def postcheck(
    source: str,
    output: str,
    *,
    language: str | None = None,
    source_language: str | None = None,
    quote_marks: tuple[str, ...] = (TRANSLATED_QUOTE_MARK,),
) -> PostCheck:
    """``language``: the output's (the channel's), ``source_language``: the source's — how
    each writes its numbers; ``quote_marks``: the channel language's translated-quote mark
    (D-26). The defaults are Phase 1's (Persian output)."""
    problems: list[str] = []
    source_norm = normalize(source)
    source_numbers = _numbers(source, source_language)
    scaled = _scaled(output, language)
    for number in sorted(_numbers(output, language) - source_numbers):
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
        if any(mark in tail for mark in quote_marks):
            translated += 1
            continue
        problems.append(f"quote:{quote[:40]}")
    return PostCheck(problems=problems, translated_quotes=translated)
