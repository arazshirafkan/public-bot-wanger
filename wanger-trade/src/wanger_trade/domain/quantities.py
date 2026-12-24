"""Numbers with their meaning: value, sign, scale (million/billion) and unit (%, basis point,
currency, barrel …), read by the notation of the text's own language.

``1.250`` is one and a quarter in English and one thousand two hundred and fifty in German;
``1 250`` is one number in Russian and French; ``3.2万亿`` is 3.2 × 10¹². An unknown language is an
error, never a guess: a number that cannot be read cannot be checked.

Pure. Used by the financial guard (domain/guard.py), which compares two such lists.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import lru_cache

from wanger_trade.domain.text import normalize_for_match

PERCENT, POINTS, BPS = "percent", "percentage_point", "bps"
#: units whose loss or change makes a figure wrong (a missing "barrels" is only imprecise)
_RATES = frozenset({PERCENT, POINTS, BPS})

_SIGNS = str.maketrans({"٫": ".", "٬": ",", "٪": "%", "−": "-", "﹣": "-", "－": "-", "‑": "-"})

# language → (thousands separator, decimal separator)
_NOTATION: dict[str, tuple[str, str]] = {
    **dict.fromkeys(("en", "fa", "ar", "zh", "ja", "ko", "hi", "ur", "he"), (",", ".")),
    **dict.fromkeys(("de", "es", "pt", "it", "tr", "id", "nl"), (".", ",")),
    **dict.fromkeys(("ru", "uk", "fr", "pl", "uz"), (" ", ",")),
}
LANGUAGES = frozenset(_NOTATION)

_LONG_SCALE = {"billion": 12, "billionen": 12, "billiard": 15}  # de/fr: Billion = 10^12
_SCALES: dict[str, dict[str, int]] = {
    "en": {"thousand": 3, "million": 6, "millions": 6, "mn": 6, "mln": 6, "billion": 9,
           "billions": 9, "bn": 9, "trillion": 12, "trillions": 12, "tn": 12, "trn": 12},
    "fa": {"هزار": 3, "میلیون": 6, "میلیارد": 9, "بیلیون": 12, "تریلیون": 12},
    "ur": {"هزار": 3, "ملین": 6, "ارب": 9, "کروڑ": 7, "لاکھ": 5},
    "ar": {"الف": 3, "الاف": 3, "ملیون": 6, "ملایین": 6, "ملیار": 9, "ملیارات": 9, "تریلیون": 12},
    "de": {"tausend": 3, "tsd.": 3, "tsd": 3, "million": 6, "millionen": 6, "mio.": 6, "mio": 6,
           "milliarde": 9, "milliarden": 9, "mrd.": 9, "mrd": 9, "bio.": 12, **_LONG_SCALE},
    "es": {"mil millones": 9, "mil": 3, "millón": 6, "millon": 6, "millones": 6, "billón": 12,
           "billones": 12},
    "pt": {"mil": 3, "milhão": 6, "milhões": 6, "mil milhões": 9, "bilhão": 9, "bilhões": 9,
           "trilhão": 12, "trilhões": 12},
    "it": {"mila": 3, "milione": 6, "milioni": 6, "miliardo": 9, "miliardi": 9},
    "fr": {"mille": 3, "million": 6, "millions": 6, "milliard": 9, "milliards": 9, "md": 9,
           "mds": 9, "billion": 12, "billions": 12},
    "tr": {"bin": 3, "milyon": 6, "mn": 6, "milyar": 9, "trilyon": 12},
    "id": {"ribu": 3, "juta": 6, "miliar": 9, "milyar": 9, "triliun": 12},
    "nl": {"duizend": 3, "miljoen": 6, "miljard": 9, "biljoen": 12},
    "pl": {"tys.": 3, "mln": 6, "mld": 9, "bln": 12},
    "ru": {"тыс.": 3, "тысяч": 3, "тысячи": 3, "тысяча": 3, "млн": 6, "миллион": 6,
           "миллиона": 6, "миллионов": 6, "млрд": 9, "миллиард": 9, "миллиарда": 9,
           "миллиардов": 9, "трлн": 12, "триллион": 12, "триллиона": 12, "триллионов": 12},
    "uk": {"тис.": 3, "тисяч": 3, "тисячі": 3, "тисяча": 3, "млн": 6, "мільйон": 6, "мільйони": 6,
           "мільйонів": 6, "млрд": 9, "мільярд": 9, "мільярди": 9, "мільярдів": 9, "трлн": 12,
           "трильйон": 12, "трильйони": 12, "трильйонів": 12},
    "uz": {"ming": 3, "mln": 6, "million": 6, "mlrd": 9, "milliard": 9, "trln": 12,
           "trillion": 12},
    "zh": {"千": 3, "万": 4, "萬": 4, "亿": 8, "億": 8, "万亿": 12, "萬億": 12, "兆": 12},
    "ja": {"千": 3, "万": 4, "億": 8, "兆": 12},
    "ko": {"천": 3, "만": 4, "억": 8, "조": 12},
    "hi": {"हजार": 3, "लाख": 5, "करोड़": 7, "अरब": 9},
    "he": {"אלף": 3, "מיליון": 6, "מיליארד": 9, "טריליון": 12},
}  # fmt: skip
#: only when glued to the digits ("4.2b", "$5m"): alone they are ordinary letters
_GLUED = {"k": 3, "m": 6, "b": 9, "t": 12}
_NO_SPACE_SCRIPTS = frozenset({"zh", "ja", "ko"})

# unit → patterns on normalized text (lower case, ZWNJ → space, Arabic letters → Persian ones).
# Order matters: "percentage point" before "percent", «واحد درصد» before «واحد».
_SUFFIX_UNITS: list[tuple[str, str]] = [
    (POINTS, r"percentage[ -]?points?|ppts?|pp|واحد درصد\w*|prozentpunkte?n?|"
             r"puntos? porcentual(?:es)?|pontos? percentua(?:l|is)|poin persentase|"
             r"foiz(?:li)? punkt\w*|відсотков\w+ пункт\w*|"
             r"points? de pourcentage|yüzde puan|puan|процентн\w+ пункт\w*|п\.\s?п\.|"
             r"نقطه میویه|نقاط میویه|个百分点|個百分點"),
    (BPS, r"basis[ -]?points?|bps?|واحد پایه|نقطه پایه|پوینت پایه|basispunkte?n?|puntos? básicos?|"
          r"pontos?[ -]base|basis poin|bazis punkt\w*|"
          r"points? de base|baz puan|базисн\w+ пункт\w*|б\.\s?п\.|نقطه اساس|نقاط اساس|"
          r"个基点|個基點|ベーシスポイント"),
    (PERCENT, r"%|percent|per cent|pct|pc|درصدی?|prozent|por ciento|pour ?cent|процент\w*|"
              r"відсот\w+|por cento|persen|foiz\w*|"
              r"بالمیه|بالمایه|فی المیه|فی المایه|パーセント"),
    ("AUD", r"australian dollars?|aud|دلار استرالیا"),
    ("CAD", r"canadian dollars?|cad|دلار کانادا"),
    ("NZD", r"new zealand dollars?|nzd|دلار نیوزیلند"),
    ("HKD", r"hong kong dollars?|hkd|دلار هنگ کنگ"),
    ("USD", r"(?:us |u\.s\. )?dollars?|usd|دلاری?|доллар\w*|долл|долар\w*|dólar(?:es)?|"
            r"dolar[ıi]?|dollar\w*|美元|دولار|\$"),
    ("EUR", r"euros?|eur|یورو(?:یی)?|евро|欧元|€|"
            r"євро|yevro|avro"),
    ("GBP", r"pounds?(?: sterling)?|sterling|gbp|پوندی?|英镑|£|"
            r"фунт\w*|جنیه استرلینی|libras?|livres?|pfund|sterlin|funt"),
    ("JPY", r"yen|jpy|ینی?|日元|円|"
            r"иен\w*|йен\w*|єн\w*|yenes|yens|ienes?|iyena|ین یابانی"),
    ("CNY", r"yuan|renminbi|rmb|cny|یوانی?|人民币|元|"
            r"юан\w*|yuanes|yuans|iuanes?"),
    ("CHF", r"(?:swiss )?francs?|chf|فرانک(?: سوییس)?"),
    ("KRW", r"won|krw|وون"),
    ("INR", r"rupees?|inr|روپیه"),
    ("TRY", r"liras?|lirası?|tl|لیر"),
    ("RUB", r"rubles?|roubles?|rub|روبلی?|рубл\w*"),
    ("AED", r"dirhams?|aed|درهم"),
    ("IRR", r"rials?|ریال"),
    ("TOMAN", r"tomans?|تومان"),
    ("BTC", r"bitcoins?|btc|بیت ?کوین"),
    ("ETH", r"ether|ethereum|eth|اتریوم|اتر"),
    ("USDT", r"usdt|tether|تتر"),
    ("barrel", r"barrels?|b/d|bpd|بشکه|баррел\w*|барел\w*|barriles|barril|barils?|"
               r"barris|varil\w*|barel\w*|بر?میل|桶"),
    ("ounce", r"(?:troy )?ounces?|oz|اونس|انس"),
    ("tonne", r"(?:metric )?tonn?e?s?|تن"),
    ("point", r"points?|واحد|پوینت"),
]  # fmt: skip
_PREFIX_UNITS: list[tuple[str, str]] = [
    ("AUD", r"a\$|au\$|aud"),
    ("CAD", r"c\$|ca\$|cad"),
    ("NZD", r"nz\$|nzd"),
    ("HKD", r"hk\$|hkd"),
    ("USD", r"us\$|usd|\$"),
    ("EUR", r"€|eur"),
    ("GBP", r"£|gbp"),
    ("¥", r"¥"),
    ("JPY", r"jpy"),
    ("CNY", r"cny|rmb"),
    ("CHF", r"chf"),
    ("INR", r"₹|inr|rs\.?"),
    ("KRW", r"₩|krw"),
    ("RUB", r"₽"),
    ("BTC", r"₿"),
    (PERCENT, r"%|yüzde|百分之"),
]
_LOOSE = frozenset({"barrel", "ounce", "tonne", "point"})

_WORDS_EN = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}  # fmt: skip
_TENS_EN = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
            "eighty": 80, "ninety": 90}  # fmt: skip
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
             "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "once": 1, "twice": 2,
             "half": 2, "dozen": 12, "hundred": 100, "اول": 1, "دوم": 2, "سوم": 3,
             "چهارم": 4, "پنجم": 5}  # fmt: skip
_WORDS_FA = {
    "یک": 1, "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6, "هفت": 7, "هشت": 8, "نه": 9,
    "ده": 10, "یازده": 11, "دوازده": 12, "سیزده": 13, "چهارده": 14, "پانزده": 15, "شانزده": 16,
    "هفده": 17, "هجده": 18, "نوزده": 19, "صد": 100, "دویست": 200, "سیصد": 300, "پانصد": 500,
}  # fmt: skip
_TENS_FA = {"بیست": 20, "سی": 30, "چهل": 40, "پنجاه": 50, "شصت": 60, "هفتاد": 70, "هشتاد": 80,
            "نود": 90}  # fmt: skip

#: a sign written as a word: «منفی ۰٫۳ درصد», "minus 0.3%"
_MINUS_WORD = re.compile(r"(?<!\w)(?:منفی|minus|negative|menos|moins|минус|eksi)\s(?=[$€£¥]?\d)")
_PLUS_WORD = re.compile(r"(?<!\w)مثبت\s(?=\d)")
_RANGE_GAP = re.compile(r"\s*(?:-|–|—|to|and|or|تا|به|الی|و|یا|bis|und|до|и|à|et|a|ile|至|到)\s*")
_AND_GAP = re.compile(r"\s*و\s*")
_YEAR_BEFORE = re.compile(r"(?:\bin|\bsince|\bby|\bof|\buntil|سال|در|تا|از)\s*$")


class UnknownNotation(ValueError):
    """The number notation of this language is not known: nothing can be verified."""


def notation(language: str) -> tuple[str, str]:
    """(thousands separator, decimal separator)"""
    if language not in _NOTATION:
        raise UnknownNotation(language)
    return _NOTATION[language]


@dataclass(frozen=True, slots=True)
class Quantity:
    values: frozenset[Decimal]  # absolute value(s); two only for "$5 to $10 million"
    mantissa: Decimal
    exponent: int
    unit: str | None
    sign: int  # the written sign: -1, 0 (none) or +1
    start: int
    end: int

    @property
    def critical(self) -> bool:
        return self.unit is not None and self.unit not in _LOOSE

    def same_value(self, other: Quantity) -> bool:
        return bool(self.values & other.values)

    def same_unit(self, other: Quantity) -> bool:
        if self.unit == other.unit:
            return True
        pair = {self.unit, other.unit}
        if "¥" in pair:
            return bool(pair & {"JPY", "CNY"})
        return pair == {None, "point"}  # an index level: "45,000" = «۴۵٬۰۰۰ واحد»


@dataclass(frozen=True, slots=True)
class Line:
    """One line of a text (a headline, a paragraph) in normalized form, with its quantities."""

    text: str
    quantities: tuple[Quantity, ...]


def _suffixes() -> str:
    return "|".join(f"(?P<u{i}>{p})" for i, (_, p) in enumerate(_SUFFIX_UNITS))


def _prefixes() -> str:
    return "|".join(f"(?P<p{i}>{p})" for i, (_, p) in enumerate(_PREFIX_UNITS))


def scales_of(language: str) -> dict[str, int]:
    """English short forms are used everywhere in market news ("bn"), except where the same
    word means something else (German "Billion")."""
    own = _SCALES[language]
    return own if language in ("de", "fr") else {**_SCALES["en"], **own}


@lru_cache(maxsize=32)
def _pattern(language: str) -> re.Pattern[str]:
    words = sorted(scales_of(language), key=len, reverse=True)
    scale = "|".join(re.escape(w) for w in words)
    end = "" if language in _NO_SPACE_SCRIPTS else r"(?!\w)"
    return re.compile(
        rf"(?:(?<![^\s(\[«\"'~])(?P<sign>[+\-–])\s?)?"
        rf"(?:(?<!\w)(?:{_prefixes()})\s?(?P<sign2>[+\-])?)?"
        rf"(?P<num>\d+(?:\.\d+)?)"
        rf"(?P<half> و نیم| and a half)?"
        rf"(?:(?P<glued>[kmbt])(?!\w)|[ -]?(?P<scale>{scale}){end})?"
        rf"(?:[ -]?(?:de |d')?(?:{_suffixes()}){end})?"
    )


def _spell_out(text: str, language: str) -> str:
    """Number words in front of a scale or a unit become digits ("two percent", «یک میلیارد»)."""
    follow = "|".join([*map(re.escape, scales_of(language)), *(p for _, p in _SUFFIX_UNITS[:-1])])
    ahead = rf"(?=[ -](?:{follow})(?!\w))"
    if language == "fa":
        tens = "|".join(_TENS_FA)
        ones = "|".join(_WORDS_FA)
        text = re.sub(
            rf"(?<!\w)({tens}) و ({ones}){ahead}",
            lambda m: str(_TENS_FA[m.group(1)] + _WORDS_FA[m.group(2)]),
            text,
        )
        words = {**_WORDS_FA, **_TENS_FA}
        text = re.sub(rf"(?<!\w)({ones}|{tens}){ahead}", lambda m: str(words[m.group(1)]), text)
        return re.sub(rf"(?<!\w)(?<!و )نیم{ahead}", "0.5", text)
    text = re.sub(r"\bquarter[ -](?:of a )?(?:percentage )?point\b", "0.25 percentage point", text)
    text = re.sub(r"\bhalf[ -](?:a )?(?:percentage )?point\b", "0.5 percentage point", text)
    tens = "|".join(_TENS_EN)
    ones = "|".join(_WORDS_EN)
    text = re.sub(
        rf"\b({tens})(?:[ -]({ones}))?{ahead}",
        lambda m: str(_TENS_EN[m.group(1)] + _WORDS_EN.get(m.group(2) or "", 0)),
        text,
    )
    text = re.sub(rf"\bhalf an? {ahead[:3]}(?:{follow})(?!\w))", "0.5 ", text)
    text = re.sub(rf"\b({ones}){ahead}", lambda m: str(_WORDS_EN[m.group(1)]), text)
    return re.sub(r"\ban? (?=(?:million|billion|trillion)\b)", "1 ", text)


def normalize_line(line: str, language: str) -> str:
    """One line, lower case, with every number as plain ``1234.5``."""
    if language not in _NOTATION:
        raise UnknownNotation(language)
    text = normalize_for_match(line.translate(_SIGNS))
    text = _PLUS_WORD.sub("+", _MINUS_WORD.sub("-", text))
    group, decimal = _NOTATION[language]
    g, d = re.escape(group), re.escape(decimal)
    text = re.sub(
        rf"(?<![\d.,])(\d{{1,3}}(?:{g}\d{{3}})+)(?:{d}(\d+))?(?![\d]|[.,]\d)",
        lambda m: m.group(1).replace(group, "") + (f".{m.group(2)}" if m.group(2) else ""),
        text,
    )
    if decimal == ",":
        text = re.sub(r"(?<![\d.,])(\d+),(\d+)(?![\d]|[.,]\d)", r"\1.\2", text)
    if language in ("fa", "ar"):  # «۲/۱ درصد» and «۲,۱ درصد» are decimals too
        text = re.sub(r"(?<![\d.,/])(\d+)[,،](\d{1,2})(?![\d]|[.,]\d)", r"\1.\2", text)
        text = re.sub(
            r"(?<![\d.,/])(\d+)/(\d+)(?= ?(?:%|درصد|هزار|میلیون|میلیارد|تریلیون))", r"\1.\2", text
        )
    if language == "en":
        text = re.sub(r"\b(vs|est|approx|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.", r"\1",
                      text)  # fmt: skip
        text = re.sub(r"\bu\.s\.(?= )", "us", text)
    text = re.sub(r"\d+(?:\.\d+){2,}", lambda m: m.group(0).replace(".", " "), text)
    return _spell_out(text, language)


def read_line(line: str, language: str) -> Line:
    text = normalize_line(line, language)
    found: list[Quantity] = []
    scales = scales_of(language)
    for match in _pattern(language).finditer(text):
        found.append(_quantity(match, scales, text))
    return Line(text, tuple(_ranges(_compounds(found, text), text)))


def read(text: str, language: str) -> list[Line]:
    return [read_line(line, language) for line in text.splitlines() if line.strip()]


def _quantity(match: re.Match[str], scales: dict[str, int], text: str) -> Quantity:
    number = Decimal(match.group("num"))
    if match.group("half"):
        number += Decimal("0.5")
    exponent = 0
    if match.group("glued"):
        exponent = _GLUED[match.group("glued")]
    elif match.group("scale"):
        exponent = scales[match.group("scale")]
    groups = match.groupdict()
    end = match.end()
    prefix = next((u for i, (u, _) in enumerate(_PREFIX_UNITS) if groups[f"p{i}"]), None)
    index = next((i for i in range(len(_SUFFIX_UNITS)) if groups[f"u{i}"]), None)
    suffix = _SUFFIX_UNITS[index][0] if index is not None else None
    if prefix is None and suffix is not None and suffix not in _RATES and not exponent:
        year = number == number.to_integral_value() and 1900 <= number <= 2100
        if year and _YEAR_BEFORE.search(text[: match.start()]):
            assert index is not None
            suffix, end = None, match.start(f"u{index}")  # "in 2025 bitcoin rose …"
    written = match.group("sign") or match.group("sign2")
    sign = 0 if not written else (1 if written == "+" else -1)
    value = number.scaleb(exponent).normalize()
    return Quantity(
        frozenset({value}), number.normalize(), exponent, prefix or suffix, sign, match.start(), end
    )


def _compounds(found: list[Quantity], text: str) -> list[Quantity]:
    """«۱ میلیارد و ۲۰۰ میلیون دلار» is one figure."""
    out: list[Quantity] = []
    for q in found:
        last = out[-1] if out else None
        if (
            last is not None
            and last.unit is None
            and last.exponent > q.exponent
            and q.unit not in _RATES
            and _AND_GAP.fullmatch(text[last.end : q.start])
            and max(q.values) < Decimal(10) ** last.exponent
        ):
            total = (max(last.values) + max(q.values)).normalize()
            mantissa = total.scaleb(-last.exponent).normalize()
            out[-1] = replace(
                last, values=frozenset({total}), mantissa=mantissa, unit=q.unit, end=q.end
            )
        else:
            out.append(q)
    return out


def _ranges(found: list[Quantity], text: str) -> list[Quantity]:
    """In "3.50 to 3.75 percent" and "$5-10 million" the unit and scale belong to both ends."""
    out = list(found)
    for i in range(len(out) - 2, -1, -1):
        first, second = out[i], out[i + 1]
        if not _RANGE_GAP.fullmatch(text[first.end : second.start]) or first.exponent:
            continue
        year = first.unit is None and 1900 <= first.mantissa <= 2100
        if year:
            continue
        unit = first.unit or (second.unit if second.critical else None)
        values = first.values
        if second.exponent and (first.unit is None or first.unit == second.unit):
            values = values | {first.mantissa.scaleb(second.exponent).normalize()}
        out[i] = replace(first, unit=unit, values=values)
    return out


def plain_words(lines: list[Line]) -> frozenset[Decimal]:
    """Number words of the source ("three members", "third") a translation may write in digits."""
    words = {**_WORDS_EN, **_TENS_EN, **_ORDINALS, **_WORDS_FA, **_TENS_FA}
    found: set[Decimal] = set()
    for line in lines:
        for word in re.findall(r"[^\W\d_]+", line.text):
            if word in words:
                found.add(Decimal(words[word]))
    return frozenset(found)


def bare_scales(lines: list[Line], language: str) -> set[int]:
    """«میلیون‌ها دلار», "billions of dollars": a scale without a figure (million and above)."""
    scales = {w: e for w, e in scales_of(language).items() if e >= 6}
    pattern = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, scales)) + r")(?!\w)")
    found: set[int] = set()
    for line in lines:
        for match in pattern.finditer(line.text):
            if not any(q.start <= match.start() < q.end for q in line.quantities):
                found.add(scales[match.group(1)])
    return found
