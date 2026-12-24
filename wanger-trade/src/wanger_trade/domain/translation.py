"""Rules for one translation of a checked Persian text, before the AI check. Pure.

"" = good enough for the AI check, else the reason. A refused translation closes only its own
language; the Persian post and the other languages are not touched. Numbers are read by the
notation of the text's own language (domain/quantities.py).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal

from wanger_trade.config.models import LanguagePack
from wanger_trade.domain import quantities as q
from wanger_trade.domain.finance_guard import FinanceGuard
from wanger_trade.domain.keywords import KeywordMatcher
from wanger_trade.domain.text import normalize_for_match

_MARKUP = re.compile(r"https?:|www\.|t\.me/|@\w|[<>#]", re.IGNORECASE)
_SCRIPTS = {
    "latin": re.compile(r"[A-Za-zÀ-ɏʻʼ]"),
    "cyrillic": re.compile(r"[\u0400-\u04FF]"),
    "arabic": re.compile(r"[\u0600-\u06FF]"),
    "han": re.compile(r"[\u4E00-\u9FFF]"),
}
_LETTER = re.compile(r"[^\W\d_]")
_SENTENCE_END = re.compile(r"[.!?;؛؟。！？；](?=\s|$)|[。！？；]")
#: a figure from here on must be in the translation; smaller ones may be written as words
KEEP_FROM = 100
#: extra room for short texts, where one long word is a big share
EXTRA_CHARS = 80


class Matcher:
    """Words of a language; without spaces between words a word is any part of the text."""

    def __init__(self, words: Sequence[str], *, spaced: bool = True) -> None:
        self._words = KeywordMatcher(words) if spaced else None
        self._parts = [] if spaced else [normalize_for_match(w) for w in words]

    def find(self, text: str) -> list[str]:
        folded = normalize_for_match(text)
        if self._words is not None:
            return self._words.find(folded)
        return [p for p in self._parts if p in folded]


class TranslationRules:
    def __init__(self, language: str, pack: LanguagePack, doubt_fa: Sequence[str]) -> None:
        self.language = language
        self.pack = pack
        self._up = Matcher(pack.up, spaced=pack.words)
        self._down = Matcher(pack.down, spaced=pack.words)
        self._hedges = Matcher(pack.hedges, spaced=pack.words)
        self._forbidden = Matcher(pack.forbidden, spaced=pack.words)
        self._common = Matcher(pack.common)
        self._doubt_fa = KeywordMatcher(doubt_fa)

    def check(
        self,
        base: tuple[str, str],
        title: str,
        summary: str,
        *,
        finance: FinanceGuard,
        max_growth: float,
    ) -> str:
        """``base``: the Persian title and summary that were published."""
        if not title.strip() or (base[1].strip() and not summary.strip()):
            return "empty"
        for before, after in zip(base, (title, summary), strict=True):
            if len(after) > len(before) * max_growth + EXTRA_CHARS:
                return "too_long"
        text, original = f"{title}\n{summary}", f"{base[0]}\n{base[1]}"
        if found := _MARKUP.search(text):
            return f"markup: {found.group(0)}"
        if words := self._forbidden.find(text):
            return f"forbidden: {words[0]}"
        return (
            self._wrong_language(text)
            or self._numbers(original, text, finance)
            or self._direction(base, title, text, finance)
            or self._certainty(base, title, text)
        )

    # ---------------------------------------------------------------- language
    def _wrong_language(self, text: str) -> str:
        letters = _LETTER.findall(text)
        own = [c for c in letters if _SCRIPTS[self.pack.script].match(c)]
        # names and tickers stay Latin everywhere; the text itself does not
        needed = 0.95 if self.pack.script == "latin" else 0.5
        if not letters or len(own) / len(letters) < needed:
            return "language: wrong script"
        lower = text.casefold()
        if bad := [c for c in self.pack.not_letters if c in lower]:
            return f"language: {bad[0]}"
        if self.pack.letters and not any(c in lower for c in self.pack.letters):
            return "language: no letter of its own"
        if self.pack.common:
            words = len(text.split())  # a bare headline may have none
            wanted = 0 if words < 7 else 1 if words < 12 else 2
            if len(self._common.find(text)) < wanted:
                return "language: no common word"
        return ""

    # ---------------------------------------------------------------- numbers
    def _numbers(self, original: str, text: str, finance: FinanceGuard) -> str:
        try:
            lines = q.read(text, self.language)
        except q.UnknownNotation:
            return f"language: number notation of {self.language} unknown"
        base_lines = q.read(original, "fa")
        base = [n for line in base_lines for n in line.quantities]
        written = [n for line in lines for n in line.quantities]
        base_words = q.plain_words(base_lines)
        falls = "down" in finance.moves(original)
        for number in written:
            same = [b for b in base if b.same_value(number)]
            if not same:
                if number.unit is None and number.values & base_words:
                    continue
                return f"new_number: {_shown(number)}"
            if not any(_same_unit(b, number) for b in same):
                return f"unit: {_shown(number)}"
            if number.sign and not any(_sign_fits(b, number, falls) for b in same):
                return f"sign: {_shown(number)}"
        for number in base:
            value = max(number.values)
            small = value < KEEP_FROM and value == value.to_integral_value()
            if small and not number.critical:
                continue
            if not any(n.same_value(number) and _same_unit(number, n) for n in written):
                return f"missing_number: {_shown(number)}"
        return ""

    # ---------------------------------------------------------------- meaning
    def _moves(self, text: str) -> set[str]:
        return {
            side for side, words in (("up", self._up), ("down", self._down)) if words.find(text)
        }

    def _direction(
        self, base: tuple[str, str], title: str, text: str, finance: FinanceGuard
    ) -> str:
        """Only a clean reversal: rise in Persian, nothing but fall in the translation. The words
        of a dozen languages are never complete; the AI check reads the rest."""
        if _reversed(finance.moves(base[0]) or finance.moves(base[1]), self._moves(title)):
            return "direction: title"
        reading = finance.read(f"{base[0]}\n{base[1]}", "fa")
        for line in q.read(text, self.language):
            for number in line.quantities:
                twins = [f for f in reading.facts if f.quantity.same_value(number)]
                if len(twins) != 1:
                    continue
                around = _sentence(line.text, number.start, number.end)
                if _reversed(twins[0].sentence_moves | twins[0].moves, self._moves(around)):
                    return f"direction: {_shown(number)}"
        return ""

    def _certainty(self, base: tuple[str, str], title: str, text: str) -> str:
        """ "may" stays "may": in the text, and in the headline when the headline has it."""
        for before, after in ((base[0], title), (f"{base[0]}\n{base[1]}", text)):
            if self._doubt_fa.find(normalize_for_match(before)) and not self._hedges.find(after):
                return "certainty: a word of doubt is missing"
        return ""


def _shown(number: q.Quantity) -> str:
    return f"{max(number.values):f} {number.unit or ''}".strip()


def _same_unit(a: q.Quantity, b: q.Quantity) -> bool:
    return a.same_unit(b) or (not a.critical and not b.critical)


def _sign_fits(base: q.Quantity, number: q.Quantity, falls: bool) -> bool:
    if base.sign:
        return base.sign == number.sign
    # "-0.3%" for «۰٫۳ درصد کاهش»: the word carries the sign
    return number.sign > 0 or falls


def _reversed(base: frozenset[str] | set[str], moves: set[str]) -> bool:
    base = set(base) & {"up", "down"}
    return len(base) == 1 and len(moves) == 1 and base != moves


def _sentence(text: str, start: int, end: int) -> str:
    first = max((m.end() for m in _SENTENCE_END.finditer(text, 0, start)), default=0)
    after = _SENTENCE_END.search(text, end)
    return text[first : after.start() if after else len(text)]


# ------------------------------------------------------------------------- figures


def number_in(value: Decimal, language: str) -> str:
    """``1250.5`` → ``1,250.5`` (en), ``1.250,5`` (de), ``1 250,5`` (ru)."""
    group, decimal = q.notation(language)
    whole, _, rest = f"{value:,f}".partition(".")
    return whole.replace(",", "\u00a0" if group == " " else group) + (
        f"{decimal}{rest}" if rest else ""
    )


def figure_in(text_fa: str, language: str) -> str | None:
    """A figure of the Persian post («۳٫۲ درصد») in another notation, without an AI. None: it has a
    word or a unit that would need a translation."""
    line = q.read_line(text_fa, "fa")
    if len(line.quantities) != 1:
        return None
    number = line.quantities[0]
    if (line.text[: number.start] + line.text[number.end :]).strip():
        return None
    sign = {-1: "-", 0: "", 1: "+"}[number.sign]
    shown = number_in(max(number.values), language)
    if number.unit is None:
        return sign + shown
    if number.unit == q.PERCENT:
        return f"{sign}%{shown}" if language == "tr" else f"{sign}{shown}%"
    if number.unit == "USD":
        return f"{sign}${shown}"
    return None


def figures_in(figures: dict[str, str | None], language: str) -> dict[str, str]:
    """All of them or none: a line without its forecast would say something else."""
    out: dict[str, str] = {}
    for role, text in figures.items():
        if text:
            shown = figure_in(text, language)
            if shown is None:
                return {}
            out[role] = shown
    return out


REASONS_FA = {
    "empty": "خالی",
    "too_long": "طولانی",
    "markup": "لینک یا علامت غیرمجاز",
    "forbidden": "عبارت سیگنالی",
    "language": "زبان اشتباه",
    "new_number": "عدد تازه",
    "missing_number": "عدد جاافتاده",
    "unit": "واحد عوض شده",
    "sign": "علامت عدد عوض شده",
    "direction": "جهت برعکس شده",
    "certainty": "قطعیت بالا رفته",
    "ai_check": "رد در بررسی AI",
    "no_answer": "مدل ترجمه نداد",
    "ai_error": "پاسخ نامعتبر AI",
}


def reason_fa(reason: str) -> str:
    kind, _, detail = reason.partition(": ")
    return REASONS_FA.get(kind, kind) + (f" ({detail})" if detail else "")
