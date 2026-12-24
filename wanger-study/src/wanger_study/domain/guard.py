"""The guard: every Persian statement against the source's own sentences. Deterministic, no AI.

A statement names its evidence; the evidence must stand word for word in the source, and the checks
then use the WHOLE sentences around it, so an excerpt cannot leave out a "not". Checked:
- numbers with their unit, amounts, percentages, dates, times, and which test a score belongs to;
- words that need a basis (config/guard.yaml ``grounded``): Iranians, Afghans, "full", "monthly" …;
- words that must survive (``kept``): negations, exceptions, "only", "at least", "may";
- Latin names, countries, study levels; no promise, advice or advertising; Persian; length; links.

Any issue means one rewrite, then the owner. ``pass`` is not proof: a second AI pass and, for
everything the screening held, the owner come after it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import time
from typing import Any

from wanger_study.config.models import AppConfig, KeptRule, words
from wanger_study.core.keywords import KeywordMatcher
from wanger_study.core.text import (
    ZWNJ,
    detect_language,
    normalize_for_match,
    normalize_numbers,
    tokens,
)
from wanger_study.domain.deadlines import DateMention, DeadlineReader, clock_times
from wanger_study.domain.draft import MAX_CONDITIONS, MAX_SUMMARY, Draft, Statement
from wanger_study.domain.jalali import GREGORIAN_MONTHS_FA, MONTHS_FA
from wanger_study.domain.sentences import sentences

_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9.'’&\-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9.'’&\-]*)*")
_LINK = re.compile(r"(?:https?://|www\.)\S+|(?<!\w)[@#]\w{2,}|<[a-zA-Z/][^>]*>", re.IGNORECASE)
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
_RANGE = re.compile(r"^\s*(?:to|and|or|bis|und|a|e|tot|en|ile|ve|تا|و|یا|-|–|—)\s*$")
#: languages that write 1.200,50
_COMMA_DECIMAL = frozenset({"de", "it", "nl", "tr"})
_JALALI = re.compile(
    r"(?<!\w)\d{1,2}\s+(?:"
    + "|".join(map(re.escape, (normalize_for_match(m) for m in MONTHS_FA)))
    + r")(?!\w)|(?<!\d)1[34]\d\d(?!\d)"
)
#: Persian month names that are nothing else («مه» is also fog, «اوت» also "out")
_MONTH_NAMES = {
    normalize_for_match(name): number
    for number, name in enumerate(GREGORIAN_MONTHS_FA, start=1)
    if len(name) > 3
}

Matcher = Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class Issue:
    kind: str
    detail: str


@dataclass(slots=True)
class GuardReport:
    issues: list[Issue] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.issues

    def add(self, kind: str, detail: str) -> None:
        issue = Issue(kind, detail[:200])
        if issue not in self.issues:
            self.issues.append(issue)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "issues": [{"kind": i.kind, "detail": i.detail} for i in self.issues],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GuardReport:
        report = cls()
        for item in (data or {}).get("issues", []):
            report.add(str(item.get("kind")), str(item.get("detail")))
        return report


@dataclass(frozen=True, slots=True)
class Number:
    value: float
    unit: str | None
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _Text:
    """One side of a comparison: normalized, with the dates and times taken out."""

    norm: str
    numbers: list[Number]
    dates: list[DateMention]
    times: set[time]


def _matcher(items: Iterable[str]) -> Matcher:
    found = KeywordMatcher(items)
    return lambda text: bool(found.find(text))


def _any(items: Iterable[str]) -> str:
    patterns = []
    for raw in sorted({normalize_for_match(i) for i in items}, key=len, reverse=True):
        body = re.escape(raw.rstrip("*")).replace(r"\ ", r"\s+")
        patterns.append(body + (r"\w*" if raw.endswith("*") else ""))
    return "|".join(patterns)


class _Kept:
    def __init__(self, rule: KeptRule) -> None:
        self.rule = rule
        self.source = _matcher(rule.source)
        self.fa = _matcher(rule.fa)
        self.ignore = re.compile(rf"(?<!\w)(?:{_any(rule.ignore)})(?!\w)") if rule.ignore else None

    def in_source(self, text: str) -> bool:
        return self.source(self.ignore.sub(" ", text) if self.ignore else text)


class StudyGuard:
    def __init__(self, config: AppConfig, reader: DeadlineReader | None = None) -> None:
        cfg = config.guard
        self._limits = config.pipeline.guard
        self._reader = reader or DeadlineReader(config.deadlines)
        self._money = frozenset(cfg.money)
        self._units = {
            side: [
                (
                    unit,
                    re.compile(rf"[\s-]*(?:{_any(getattr(pair, side))})(?!\w)"),
                    re.compile(rf"(?<!\w)(?:{_any(getattr(pair, side))})\s*$"),
                    re.compile(rf"(?:{_any(getattr(pair, side))})\s*$"),
                )
                for unit, pair in cfg.units.items()
            ]
            for side in ("source", "fa")
        }
        self._scales = [
            (factor, re.compile(rf"[\s-]*(?:{_any(names)})(?!\w)"))
            for factor, names in cfg.scales.items()
        ]
        self._words = {
            normalize_for_match(word): value
            for value, names in cfg.number_words.items()
            for word in names
        }
        self._word = re.compile(rf"(?<!\w)(?:{_any(self._words)})(?!\w)")
        self._not_numbers = re.compile(rf"(?<!\w)(?:{_any(cfg.not_numbers)})(?!\w)")
        self._scores = {
            name: (
                re.compile(rf"(?<!\w)(?:{_any(pair.source)})(?!\w)"),
                re.compile(rf"(?<!\w)(?:{_any(pair.fa)})(?!\w)"),
            )
            for name, pair in cfg.scores.items()
        }
        self._grounded = [(KeywordMatcher(pair.fa), _matcher(pair.source)) for pair in cfg.grounded]
        self._kept = [_Kept(rule) for rule in cfg.kept]
        self._forbidden = KeywordMatcher(cfg.forbidden)
        self._priority_source = _matcher(words(config.facts.priority_conditions))
        self._countries = {
            c.id: (
                KeywordMatcher(c.names.get("fa", [])),
                _matcher(words(c.names)),
                re.compile("|".join(rf"(?<!\w){re.escape(code)}(?!\w)" for code in c.codes))
                if c.codes
                else None,
            )
            for c in config.countries.countries
        }
        self._levels = {t.id: _matcher(words(t.keywords)) for t in config.levels.levels}
        self._level_fa = KeywordMatcher(
            [w for t in config.levels.levels for w in t.keywords.get("fa", [])]
        )
        self._level_of = {
            normalize_for_match(w): t.id
            for t in config.levels.levels
            for w in t.keywords.get("fa", [])
        }

    # ------------------------------------------------------------------ public
    def check(
        self,
        draft: Draft,
        source: str,
        language: str,
        *,
        countries: Sequence[str] = (),
        levels: Sequence[str] = (),
        by_human: bool = False,
    ) -> GuardReport:
        """``countries``/``levels``: what the bot itself found (an institution's country need not
        be in its text). ``by_human``: the owner's own text has no evidence; it is compared with
        the whole source and the result is only shown."""
        report = GuardReport()
        self._shape(draft, report)
        whole = normalize_for_match(source)
        phrase = f" {' '.join(tokens(source))} "
        own = [s for part in source.split("\n") for s in sentences(part)]
        for statement in draft.statements():
            title = statement is draft.title
            basis = source if by_human else self._basis(statement, own, report)
            if not basis:
                continue
            self._facts(statement.text, basis, language, report)
            self._scores_of(statement.text, basis, language, report)
            self._words_of(statement.text, basis, report)
            if not by_human:
                self._kept_words(statement.text, basis, title, report)
            self._names(statement.text, source, whole, phrase, countries, levels, report)
        for name in draft.names:
            if name.fa and normalize_for_match(name.fa) in normalize_for_match(self._all(draft)):
                self._latin(name.original, phrase, report)
        if self._priority_source(whole) and not re.search(
            r"ایران|افغان", normalize_for_match(self._all(draft))
        ):
            report.add("nationality_left_out", "ایران/افغانستان")
        return report

    # ------------------------------------------------------------------ shape
    @staticmethod
    def _all(draft: Draft) -> str:
        return "\n".join(s.text for s in draft.statements())

    def _shape(self, draft: Draft, report: GuardReport) -> None:
        if not draft.title.text:
            report.add("empty", "عنوان")
        if not draft.summary:
            report.add("empty", "خلاصه")
        if len(draft.summary) > MAX_SUMMARY or len(draft.conditions) > MAX_CONDITIONS:
            report.add("too_long", "تعداد جمله‌ها")
        if len(draft.title.text) > self._limits.max_title_chars:
            report.add("too_long", "عنوان")
        for statement in draft.statements():
            text = statement.text
            if len(text) > self._limits.max_statement_chars:
                report.add("too_long", text[:60])
            if text and detect_language(text) not in ("fa", "ar"):
                report.add("not_persian", text[:60])
            for hit in _LINK.findall(text):
                report.add("forbidden_markup", str(hit))
            for hit in self._forbidden.find(normalize_for_match(text)):
                report.add("forbidden_phrase", hit)
        whole = self._all(draft)
        if whole.strip() and detect_language(whole) == "ar":
            report.add("not_persian", whole[:60])

    # ------------------------------------------------------------------ evidence
    @staticmethod
    def _basis(statement: Statement, own: Sequence[str], report: GuardReport) -> str:
        """The whole source sentences that hold the evidence."""
        if not statement.evidence:
            report.add("without_evidence", statement.text[:80])
            return ""
        flat: list[tuple[str, int]] = [(t, i) for i, s in enumerate(own) for t in tokens(s)]
        stream = [t for t, _ in flat]
        used: set[int] = set()
        for excerpt in statement.evidence:
            wanted = tokens(excerpt)
            if not wanted:
                continue
            at = [
                i
                for i in range(len(stream) - len(wanted) + 1)
                if stream[i : i + len(wanted)] == wanted
            ]
            if not at:
                report.add("evidence_not_in_source", excerpt[:80])
                return ""
            for i in at:  # a phrase that stands twice brings both sentences
                used |= {index for _, index in flat[i : i + len(wanted)]}
        if not used:
            report.add("without_evidence", statement.text[:80])
        return "\n".join(own[i] for i in sorted(used))

    # ------------------------------------------------------------------ numbers, dates, times
    def _read(self, text: str, side: str, language: str) -> _Text:
        dates = self._reader.mentions(text)
        times, spans = clock_times(text)
        chars = list(text)
        for start, end in [*((d.start, d.end) for d in dates), *spans]:
            chars[start:end] = " " * (end - start)
        rest = "".join(chars).replace(ZWNJ, " ")
        if language in _COMMA_DECIMAL and side == "source":
            rest = re.sub(
                r"(?<![\d.,])\d{1,3}(?:\.\d{3})+(?!\d)", lambda m: m[0].replace(".", ""), rest
            )
            rest = re.sub(r"(\d),(\d{1,2})(?!\d)", r"\1.\2", rest)
        norm = normalize_numbers(rest)
        return _Text(norm, self._numbers(norm, side), dates, times)

    def _numbers(self, norm: str, side: str) -> list[Number]:
        found: list[tuple[float, int, int]] = [
            (float(m[0]), m.start(), m.end()) for m in _NUMBER.finditer(norm)
        ]
        masked = self._not_numbers.sub(lambda m: "_" * len(m[0]), norm)
        found += [
            (float(self._words[" ".join(m[0].split())]), m.start(), m.end())
            for m in self._word.finditer(masked)
        ]
        out: list[Number] = []
        for value, start, end in sorted(found, key=lambda f: f[1]):
            for factor, pattern in self._scales:
                if scale := pattern.match(norm, end):
                    value, end = value * factor, scale.end()
                    break
            out.append(Number(value, self._unit(norm, start, end, side), start, end))
        for i in range(len(out) - 2, -1, -1):  # "900 to 1,200 euros": both are euros
            a, b = out[i], out[i + 1]
            if a.unit is None and b.unit and _RANGE.match(norm[a.end : b.start]):
                out[i] = Number(a.value, b.unit, a.start, a.end)
        return out

    def _unit(self, norm: str, start: int, end: int, side: str) -> str | None:
        for unit, after, _, _ in self._units[side]:
            if after.match(norm, end):
                return unit
        before = norm[max(0, start - 20) : start]
        for unit, _, word, symbol in self._units[side]:
            if unit in self._money and (word.search(before) or symbol.search(before[-4:])):
                return unit
        return None

    def _facts(self, text: str, basis: str, language: str, report: GuardReport) -> None:
        said, given = self._read(text, "fa", "fa"), self._read(basis, "source", language)
        for number in said.numbers:
            shown = said.norm[max(0, number.start - 12) : number.end + 14].strip()
            units = {g.unit for g in given.numbers if abs(g.value - number.value) < 1e-9}
            if not units:
                if not _in_dates(number, given.dates):
                    report.add("number_not_in_source", shown)
            elif not self._same_unit(number.unit, units):
                kind = "unit_missing" if number.unit is None else "unit_changed"
                report.add(kind, shown)
        for day in said.dates:
            if not any(_same_date(day, other) for other in given.dates):
                report.add("date_not_in_source", day.raw)
        for moment in said.times - given.times:
            report.add("time_not_in_source", moment.strftime("%H:%M"))
        norm = normalize_numbers(text)
        if (jalali := _JALALI.search(norm)) and not _JALALI.search(normalize_numbers(basis)):
            report.add("jalali_date", jalali[0])
        months = {d.month for d in given.dates}
        for name, month in _MONTH_NAMES.items():
            named = re.search(rf"(?<!\w){name}(?!\w)", norm) is not None
            if named and month not in months and not self._reader.names_month(basis, month):
                report.add("date_not_in_source", name)

    def _same_unit(self, unit: str | None, given: set[str | None]) -> bool:
        if unit in given:
            return True
        if unit is None:
            return not given <= self._money
        return unit == "dollar" and "usd" in given  # US dollars are what «دلار» means in Persian

    # ------------------------------------------------------------------ scores
    def _scores_of(self, text: str, basis: str, language: str, report: GuardReport) -> None:
        said, given = self._read(text, "fa", "fa"), self._read(basis, "source", language)
        for name, (source_name, fa_name) in self._scores.items():
            claimed = _nearest(said, fa_name)
            if not claimed:
                continue
            stated = _nearest(given, source_name)
            if not source_name.search(given.norm):
                report.add("name_not_in_source", name.upper())
            elif stated and not claimed & stated:
                report.add("score_swapped", f"{name.upper()} {min(claimed):g}")

    # ------------------------------------------------------------------ words
    def _words_of(self, text: str, basis: str, report: GuardReport) -> None:
        said, given = normalize_for_match(text), normalize_for_match(basis)
        for fa, source in self._grounded:
            hits = fa.find(said)
            if hits and not source(given):
                report.add("not_in_source", hits[0])

    def _kept_words(self, text: str, basis: str, title: bool, report: GuardReport) -> None:
        said = normalize_for_match(text)
        given = self._read(basis, "source", "en").norm  # without dates: "31 May" is not "may"
        numbers = bool(self._read(text, "fa", "fa").numbers)
        for kept in self._kept:
            if (title and not kept.rule.title) or (kept.rule.with_number and not numbers):
                continue
            if kept.in_source(given) and not kept.fa(said):
                report.add("meaning_lost", f"{kept.rule.label}: {text[:80]}")

    # ------------------------------------------------------------------ names
    def _names(
        self,
        text: str,
        source: str,
        whole: str,
        phrase: str,
        countries: Sequence[str],
        levels: Sequence[str],
        report: GuardReport,
    ) -> None:
        for match in _LATIN.finditer(text):
            self._latin(match.group(0), phrase, report)
        said = normalize_for_match(text)
        for country, (fa, names, codes) in self._countries.items():
            hits = fa.find(said)
            if not hits or country in countries or names(whole) or (codes and codes.search(source)):
                continue
            report.add("name_not_in_source", hits[0])
        for hit in self._level_fa.find(said):
            level = self._level_of[" ".join(hit.split())]
            if level not in levels and not self._levels[level](whole):
                report.add("not_in_source", hit)

    @staticmethod
    def _latin(raw: str, phrase: str, report: GuardReport) -> None:
        name = tokens(raw.strip(" .'’-"))
        if len("".join(name)) >= 2 and f" {' '.join(name)} " not in phrase:
            report.add("name_not_in_source", raw)


def _same_date(said: DateMention, given: DateMention) -> bool:
    """The Persian date may leave the year or the day out, never add one."""
    if not said.clear or not given.clear or said.month != given.month:
        return False
    return said.year in (None, given.year) and said.day in (None, given.day)


def _in_dates(number: Number, dates: Sequence[DateMention]) -> bool:
    """«۲۰۲۷» alone, when the source has it inside a date."""
    return number.unit is None and any(d.year == number.value for d in dates)


def _nearest(text: _Text, name: re.Pattern[str]) -> set[float]:
    """The unit-free number(s) nearest to each mention of a test."""
    out: set[float] = set()
    for match in name.finditer(text.norm):
        gaps = [
            (max(n.start - match.end(), match.start() - n.end), n.value)
            for n in text.numbers
            if n.unit is None
        ]
        near = min((g for g, _ in gaps), default=99)
        if near <= 40:
            out |= {value for gap, value in gaps if gap == near}
    return out


LABELS_FA = {
    "number_not_in_source": "عدد در منبع نیست",
    "unit_changed": "واحد عدد عوض شده",
    "unit_missing": "واحد عدد افتاده",
    "date_not_in_source": "تاریخ در منبع نیست",
    "time_not_in_source": "ساعت در منبع نیست",
    "jalali_date": "تاریخ شمسی در منبع نیست",
    "score_swapped": "نمره مال آزمون دیگری است",
    "not_in_source": "در جملهٔ منبع نیست",
    "meaning_lost": "قید منبع افتاده",
    "nationality_left_out": "منبع از این ملیت نام برده و متن نه",
    "name_not_in_source": "نام در منبع نیست",
    "without_evidence": "جملهٔ بدون شاهد",
    "evidence_not_in_source": "شاهد در منبع نیست",
    "forbidden_phrase": "وعده، توصیه یا تبلیغ",
    "forbidden_markup": "لینک یا نشانهٔ غیرمجاز",
    "not_persian": "متن فارسی نیست",
    "too_long": "طولانی",
    "empty": "خالی",
    "unsupported": "بررسی دوم AI این جمله را تأیید نکرد",
    "not_verified": "بررسی دوم AI انجام نشد",
}


def problems(report: GuardReport) -> list[str]:
    """What the rewrite must fix, for the prompt."""
    return [f"{i.kind}: {i.detail}" for i in report.issues]


def describe(report: GuardReport, limit: int = 6) -> list[str]:
    """Persian lines for the owner's card."""
    lines = [f"{LABELS_FA.get(i.kind, i.kind)}: {i.detail}" for i in report.issues[:limit]]
    if len(report.issues) > limit:
        lines.append(f"و {len(report.issues) - limit} مورد دیگر")
    return lines
