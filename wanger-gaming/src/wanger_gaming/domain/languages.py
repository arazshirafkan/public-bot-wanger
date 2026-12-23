"""How one language writes numbers, months, rumours (config/languages.yaml). Pure.

``LanguageRules.quantities`` reads the numbers of a text with the conventions of ITS language, so
German ``1.250``, Russian ``1 250``, English ``1,250`` and Persian ``۱٬۲۵۰`` are one value,
 and ``1.5 billion`` / ``1,5 Mrd.`` / ``15亿`` are one value too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property

from wanger_gaming.config.models import LanguageConfig
from wanger_gaming.domain.text import ZWNJ, normalize_for_match, to_ascii_digits

_SEPARATORS = ".,٬٫،'’"
_TOKEN = re.compile(rf"\d+(?:[{_SEPARATORS}]\d+)*")
#: "patch 1.250", "v2.0.1": a version is a name, copied literally in every language
_VERSION = re.compile(
    r"(?:\b(?:patch|version|versión|versão|versione|update|firmware|build|обновлени\w+|верси\w+|патч\w*)"
    r"\s+|\bv\.?\s?)(\d+(?:\.\d+)+)"
)
_LINK = re.compile(r"(?:https?://|www\.)\S+|(?<!\w)@\w{3,}|<[a-zA-Z/][^>]*>", re.IGNORECASE)
_SCRIPTS = {
    "latin": re.compile(r"[A-Za-zÀ-ɏʻʼ]"),
    "cyrillic": re.compile(r"[Ѐ-ӿ]"),
    "arabic": re.compile(r"[؀-ۿ]"),
    "han": re.compile(r"[㐀-鿿]"),
}
_LETTER = re.compile(r"[^\W\d_]")
#: scales that are also part of names ("4K", "8K"): both readings are kept
_LETTER_SCALES = frozenset({"k", "m", "b"})


_FULLWIDTH = str.maketrans({"，": " , ", "、": " , ", "；": " ; ", "：": ": ", "。": ". "})


def fold(text: str) -> str:
    """For matching: like ``normalize_for_match`` but a half-space joins («می‌شود» is one word, so
    its «می» is never taken for the month May)."""
    return normalize_for_match(text.translate(_FULLWIDTH).replace(ZWNJ, ""))


def squeeze(text: str) -> str:
    """Letters and digits only: "Series X|S" = "Series X/S", "Spider-Man" = "Spider Man"."""
    return re.sub(r"[\W_]+", "", fold(text))


class WordList:
    """Keywords on folded text. ``*`` at the end (or start) matches any ending (beginning)."""

    def __init__(
        self,
        words: Iterable[str],
        *,
        boundaries: bool = True,
        prefixes: Sequence[str] = (),
        case: bool = False,
    ) -> None:
        self._fold = (lambda t: t.replace(ZWNJ, "")) if case else fold
        parts = []
        for raw in words:
            core = self._fold(raw.strip("*"))
            if not core:
                continue
            body = re.escape(core).replace(r"\ ", r"\s+")
            parts.append(
                (r"\w*" if raw.startswith("*") else "")
                + body
                + (r"\w*" if raw.endswith("*") else "")
            )
        parts.sort(key=len, reverse=True)
        prefix = f"(?:{'|'.join(map(re.escape, prefixes))})?" if prefixes else ""
        core_re = f"{prefix}(?:{'|'.join(parts)})"
        self._regex = (
            re.compile(rf"(?<!\w){core_re}(?!\w)" if boundaries else core_re) if parts else None
        )

    def find(self, text: str) -> list[str]:
        if self._regex is None:
            return []
        return list(dict.fromkeys(m.group(0) for m in self._regex.finditer(self._fold(text))))

    def count(self, text: str) -> int:
        return 0 if self._regex is None else len(self._regex.findall(self._fold(text)))


@dataclass(frozen=True, slots=True)
class Quantity:
    """One number of a text. ``options``: its possible readings, each a set of values (usually
    one). Only "1 250" is truly ambiguous: one number, or two next to each other."""

    text: str
    options: tuple[frozenset[str], ...]
    percent: bool = False

    @property
    def values(self) -> frozenset[str]:
        return frozenset().union(*self.options)


def _canonical(value: Decimal) -> str:
    return format(value.normalize(), "f")


def known_values(quantities: Iterable[Quantity]) -> set[str]:
    out: set[str] = set()
    for q in quantities:
        out |= q.values
    return out


class LanguageRules:
    def __init__(self, code: str, cfg: LanguageConfig) -> None:
        self.code = code
        self.cfg = cfg
        words = cfg.word_boundaries

        def wordlist(items: Iterable[str]) -> WordList:
            return WordList(items, boundaries=words, prefixes=cfg.prefixes)

        self.hedges = wordlist(cfg.hedges)
        self.certain = wordlist(cfg.certain)
        self._common = wordlist(cfg.common_words)
        self._months = [
            WordList(m, prefixes=cfg.prefixes, case=cfg.month_case, boundaries=words)
            for m in cfg.month_words
        ]
        self._group_space = " " in cfg.group
        scales: dict[str, int] = {}
        patterns = []
        for word, power in cfg.scales.items():
            core = fold(word.rstrip("*"))
            scales[core] = power
            patterns.append((core, re.escape(core).replace(r"\ ", r"\s+"), word.endswith("*")))
        patterns.sort(key=lambda p: len(p[0]), reverse=True)
        self._scales = scales
        end = r"(?!\w)" if words else ""
        body = "|".join(
            f"(?P<s{i}>{p}){r'\w*' if star else ''}" for i, (_c, p, star) in enumerate(patterns)
        )
        self._scale_names = [core for core, _p, _s in patterns]
        self._scale = re.compile(rf"[\s\-]?(?:{'多|余|' if not words else ''})(?:{body}){end}")
        percent = "|".join(
            re.escape(fold(p.rstrip("*"))) + (r"\w*" if p.endswith("*") else "")
            for p in cfg.percent
        )
        self._percent_after = re.compile(rf"\s?(?:{percent})") if percent else None
        before = "|".join(re.escape(fold(p)) for p in cfg.percent_before)
        self._percent_before = re.compile(rf"(?:{before})\s?$") if before else None
        self._number_words = {
            fold(w.rstrip("*")): n for w, n in cfg.number_words.items() if not w.endswith("*")
        }
        self._number_stems = {
            fold(w.rstrip("*")): n for w, n in cfg.number_words.items() if w.endswith("*")
        }

    # ---------------------------------------------------------------- numbers
    def quantities(self, text: str, *, versions: Iterable[str] = ()) -> list[Quantity]:
        """The numbers written with digits. ``versions``: literal version numbers to skip."""
        plain = to_ascii_digits(fold(text))
        for version in versions:
            plain = re.sub(rf"(?<![\d.]){re.escape(version)}(?![\d]|\.\d)", " ", plain)
        if self.code == "zh":
            plain = re.sub(r"(?<!\d)(?:1[0-2]|[1-9])\s?月", " ", plain)  # a month, not a number
        found: list[Quantity] = []
        pos = 0
        while (match := _TOKEN.search(plain, pos)) is not None:
            start, pos = match.span()
            raws = [match.group(0)]
            if self._group_space and re.fullmatch(r"\d{1,3}", raws[0]):
                while more := re.compile(r" (\d{3})(?![\d])").match(plain, pos):
                    raws.append(more.group(1))
                    pos = more.end()
            power, letter = 0, False
            scale = self._scale.match(plain, pos) if self._scales else None
            if scale is not None:
                index = next(i for i in range(len(self._scale_names)) if scale.group(f"s{i}"))
                name = self._scale_names[index]
                power, letter = self._scales[name], name in _LETTER_SCALES
                pos = scale.end()
            options = self._options(raws, power, letter)
            if self.code == "zh" and power == 8:  # 1亿2000万 = 120,000,000
                rest = re.compile(r"(\d+(?:\.\d+)?)万").match(plain, pos)
                if rest is not None:
                    total = Decimal(next(iter(options[0]))) + Decimal(rest.group(1)).scaleb(4)
                    options = (frozenset({_canonical(total)}),)
                    pos = rest.end()
            percent = bool(self._percent_after and self._percent_after.match(plain, pos)) or bool(
                self._percent_before and self._percent_before.search(plain[:start])
            )
            found.append(Quantity(plain[start:pos].strip(), options, percent))
        return found

    def _options(self, raws: list[str], power: int, letter: bool) -> tuple[frozenset[str], ...]:
        if len(raws) > 1:
            joined = Decimal("".join(raws)).scaleb(power)
            apart = [_canonical(Decimal(r)) for r in raws[:-1]]
            last = _canonical(Decimal(raws[-1]).scaleb(power))
            return (frozenset({_canonical(joined)}), frozenset([*apart, last]))
        values = self._read(raws[0])
        if not power or len(values) != 1 or not re.fullmatch(r"\d+(?:\.\d+)?", values[0]):
            return (frozenset(values),)
        scaled = _canonical(Decimal(values[0]).scaleb(power))
        return (frozenset({values[0]}), frozenset({scaled})) if letter else (frozenset({scaled}),)

    def _read(self, raw: str) -> list[str]:
        """One token without spaces → its value(s), with this language's separators."""
        seps = [c for c in raw if not c.isdigit()]
        if not seps:
            return [_canonical(Decimal(raw))]
        kinds = list(dict.fromkeys(seps))
        grouped = re.fullmatch(rf"\d{{1,3}}(?:[{_SEPARATORS}]\d{{3}})+", raw) is not None
        digits = re.sub(r"\D", "", raw)
        if len(kinds) == 2 and seps.count(kinds[1]) == 1:  # 1.250,50 / 1,250.50
            whole, _, part = raw.rpartition(kinds[1])
            return [_canonical(Decimal(re.sub(r"\D", "", whole) + "." + part))]
        if len(kinds) == 1:
            sep = kinds[0]
            if len(seps) == 1 and sep in self.cfg.decimal:
                return [_canonical(Decimal(raw.replace(sep, ".")))]
            if grouped and sep in self.cfg.group:
                return [_canonical(Decimal(digits))]
            if len(seps) == 1:
                return [_canonical(Decimal(raw.replace(sep, ".")))]
        parts = re.split(r"\D", raw)
        if len(parts) == 3 and len(parts[2]) == 4 and int(parts[0]) <= 31 and int(parts[1]) <= 12:
            return [_canonical(Decimal(p)) for p in parts]  # 15.02.2027
        return [raw]  # 1.2.3: a version, compared literally

    def number_words(self, text: str) -> set[str]:
        """Values written as words ("two million", "zweite")."""
        out: set[str] = set()
        words = re.findall(r"[^\W\d_]+", fold(text))
        for n, word in enumerate(words):
            value = self._number_words.get(word)
            if value is None:
                value = next((v for s, v in self._number_stems.items() if word.startswith(s)), None)
            if value is None:
                continue
            out.add(str(value))
            power = self._scales.get(words[n + 1]) if n + 1 < len(words) else None
            if power is not None:
                out.add(_canonical(Decimal(value).scaleb(power)))
        return out

    # ---------------------------------------------------------------- dates, language
    def months(self, text: str) -> set[int]:
        return {
            n for n, words in enumerate(self._months, start=1) if words.find(self._month_text(text))
        }

    def _month_text(self, text: str) -> str:
        # Chinese has no word boundaries: 12月 also ends in "2月"
        return re.sub(r"(?<!\d)(\d{1,2})\s?月", r" \1月 ", text) if self.code == "zh" else text

    def foreign_reason(self, text: str) -> str:
        """'' when ``text`` is written in this language, else why not."""
        letters = _LETTER.findall(text)
        if not letters:
            return "no text"
        script = _SCRIPTS[self.cfg.script]
        share = sum(1 for c in letters if script.match(c)) / len(letters)
        if share < self.cfg.min_share:
            return f"script {self.cfg.script} is only {share:.0%}"
        lowered = text.casefold()
        if bad := sorted(set(self.cfg.forbidden_chars) & set(lowered)):
            return "letters of another language: " + "".join(bad[:5])
        if self.cfg.required_any and not set(self.cfg.required_any) & set(lowered):
            return "no letter typical of the language"
        words = len(text.split())  # a headline of a few words may have none of them
        needed = 2 if words >= 15 else 1 if words >= 9 else 0
        if self.cfg.common_words and self._common.count(text) < needed:
            return "no common words of the language"
        return ""

    def common_count(self, text: str) -> int:
        return self._common.count(text)

    @cached_property
    def digit_table(self) -> dict[int, str]:
        return dict(enumerate(self.cfg.digits, start=ord("0"))) if self.cfg.digits else {}

    # ---------------------------------------------------------------- writing
    def format_number(self, value: int) -> str:
        group = self.cfg.group[0] if self.cfg.group else ","
        group = "\u00a0" if group == " " else group
        return f"{value:,}".replace(",", group).translate(self.digit_table)

    def format_date(self, date: PartialDate) -> str:
        shape = date.shape
        if not shape:
            return ""
        month = self.cfg.months[date.month - 1] if date.month else ""
        alone = (self.cfg.months_alone or self.cfg.months)[date.month - 1] if date.month else ""
        text = self.cfg.dates[shape].format(
            y=date.year or "",
            month=month,
            month_alone=alone,
            d=date.day or "",
            q=date.quarter or "",
        )
        return text.strip().translate(self.digit_table)


@dataclass(frozen=True, slots=True)
class PartialDate:
    """A release date as precise as the source states it."""

    year: int | None = None
    month: int | None = None
    day: int | None = None
    quarter: int | None = None

    @property
    def shape(self) -> str:
        if self.month and self.day:
            return "ymd" if self.year else "md"
        if self.month:
            return "ym" if self.year else "m"
        if self.quarter and self.year:
            return "yq"
        return "y" if self.year else ""


def versions_in(text: str) -> list[str]:
    return list(dict.fromkeys(_VERSION.findall(fold(text))))


def forbidden_markup(text: str) -> str:
    match = _LINK.search(text)
    return match.group(0) if match else ""
