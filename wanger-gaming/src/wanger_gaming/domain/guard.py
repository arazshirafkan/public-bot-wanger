"""Hallucination guard, layer 1: the English base text against its source. Deterministic, no AI.

The source may be in any language of config/languages.yaml, so its numbers and months are read
with ITS conventions and the draft's with the English ones:
- every number, percentage and month of the draft must be in the source;
- every declared name, and every capitalised word inside a sentence, must be in the source;
- quotations and claims need (nearly) verbatim evidence; so do the release date and platforms;
- a rumour must read like one.
Any issue: one rewrite without the unsupported parts, then a human. Never published as it is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Any

from wanger_gaming.config.models import GuardConfig
from wanger_gaming.domain.base_text import BaseDraft, Certainty
from wanger_gaming.domain.languages import (
    LanguageRules,
    PartialDate,
    fold,
    forbidden_markup,
    known_values,
    versions_in,
)
from wanger_gaming.domain.names import PlatformNames, has_name
from wanger_gaming.domain.text import to_ascii_digits, tokens

_QUOTED = re.compile(r"“([^”]{2,})”|\"([^\"]{2,})\"|«([^»]{2,})»")
_CAPITAL = re.compile(r"(?<![\w'’])[A-Z][\w'’&.\-]*")
_NUMERIC_DATE = re.compile(r"\b(\d{1,4})[./-](\d{1,2})[./-](\d{1,4})\b")
_THIRD = re.compile(r"\b(?:first|third)-(?:person|party)\b", re.IGNORECASE)
#: capitalised words that a translation into English may add although the source spells them
#: otherwise. Only used for sources in another language.
_ENGLISH_WORDS = frozenset(
    {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "english"}
    | {"french", "german", "spanish", "russian", "japanese", "chinese", "korean", "italian"}
    | {"polish", "canadian", "american", "british", "european", "iranian", "europe", "germany"}
    | {"france", "spain", "russia", "japan", "china", "korea", "italy", "poland", "canada"}
    | {"uk", "us", "usa", "eu", "iran"}
)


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

    def lines(self) -> list[str]:
        return [f"{i.kind}: {i.detail}" for i in self.issues]


def window_similarity(needle: str, haystack: str) -> float:
    """How well ``needle`` appears as one contiguous passage of ``haystack`` (0..1)."""
    words, hay = tokens(needle), tokens(haystack)
    if not words or not hay:
        return 0.0
    if f" {' '.join(words)} " in f" {' '.join(hay)} ":
        return 1.0
    size = len(words)
    best = 0.0
    for start in range(max(1, len(hay) - size + 1)):
        window = hay[start : start + size + max(1, size // 5)]
        best = max(best, SequenceMatcher(None, words, window, autojunk=False).ratio())
        if best >= 0.99:
            break
    return best


@dataclass(frozen=True, slots=True)
class Source:
    """The text the AI was given, with the rules of its language."""

    text: str
    rules: LanguageRules

    def numbers(self, text: str | None = None) -> set[str]:
        text = self.text if text is None else text
        return (
            known_values(self.rules.quantities(text, versions=versions_in(text)))
            | self.rules.number_words(text)
            | {"1"}
        )

    def percents(self) -> set[str]:
        return known_values(q for q in self.rules.quantities(self.text) if q.percent)

    def months(self, text: str | None = None) -> set[int]:
        text = self.text if text is None else text
        found = self.rules.months(text)
        for a, b, c in _NUMERIC_DATE.findall(to_ascii_digits(text)):
            parts = (int(b), int(a)) if len(c) == 4 else (int(b), int(c))
            found |= {p for p in parts if 1 <= p <= 12}
        return found


def check(
    draft: BaseDraft,
    source: Source,
    *,
    english: LanguageRules,
    cfg: GuardConfig,
    certainty: Certainty,
    platforms: PlatformNames,
) -> GuardReport:
    report = GuardReport()
    _shape(draft, english, cfg, report)
    _numbers(draft, source, english, report)
    _names(draft, source, english, platforms, report)
    _quotes(draft, source, cfg, report)
    for claim in draft.claims:
        if not claim.evidence.strip():
            report.add("claim_without_evidence", claim.text)
        elif window_similarity(claim.evidence, source.text) < cfg.evidence_min_similarity:
            report.add("evidence_not_in_source", claim.evidence)
    for name in platforms.accepted(draft.platforms, source.text)[1]:
        report.add("platform_not_in_source", name)
    if draft.release is not None and release_date(draft, source, cfg) is None:
        report.add("release_not_in_source", draft.release.evidence or "no evidence")
    if certainty is Certainty.RUMOR and not hedged(draft, english):
        report.add("rumor_as_fact", draft.title)
    return report


def hedged(draft: BaseDraft, english: LanguageRules) -> bool:
    return bool(english.hedges.find(draft.text))


def _shape(draft: BaseDraft, english: LanguageRules, cfg: GuardConfig, report: GuardReport) -> None:
    for name, text, limit in (
        ("title", draft.title, cfg.max_title_chars),
        ("summary", draft.summary, cfg.max_summary_chars),
    ):
        if not text:
            report.add("empty", name)
        if len(text) > limit:
            report.add("too_long", f"{name} {len(text)} chars")
        if bad := forbidden_markup(text):
            report.add("forbidden_markup", bad)
    if draft.summary and (reason := english.foreign_reason(draft.summary)):
        report.add("not_english", reason)


def _numbers(draft: BaseDraft, source: Source, english: LanguageRules, report: GuardReport) -> None:
    allowed, percents = source.numbers(), source.percents()
    plain_source = to_ascii_digits(source.text)
    for text in (
        draft.title,
        draft.summary,
        *(c.text for c in draft.claims),
        *(q.text for q in draft.quotes),
    ):
        versions = [v for v in versions_in(text) if v in plain_source]
        for q in english.quantities(text, versions=versions):
            if not any(option <= allowed for option in q.options):
                report.add("number_not_in_source", q.text)
            elif q.percent and not q.values & percents:
                report.add("number_not_in_source", f"{q.text}%")
        if source.rules.cfg.number_words:
            words = english.number_words(_THIRD.sub(" ", text))
            for value in sorted(words - allowed):
                if float(value) >= 3:
                    report.add("number_not_in_source", f"{value} (as a word)")
        for month in sorted(english.months(text) - source.months()):
            report.add("date_not_in_source", english.cfg.months[month - 1])


def _names(
    draft: BaseDraft,
    source: Source,
    english: LanguageRules,
    platforms: PlatformNames,
    report: GuardReport,
) -> None:
    known = " ".join([source.text, *platforms.find(source.text)])
    for ref in draft.names:
        if has_name(ref.name, draft.text) and not has_name(ref.name, known):
            report.add("name_not_in_source", ref.name)
    words = set(tokens(known))
    foreign = source.rules.code != "en"
    caps = _CAPITAL.findall(draft.title)
    title_case = len(caps) > 0.6 * max(1, len(draft.title.split()))
    for text in ([] if title_case else [draft.title]) + [draft.summary]:
        for match in _CAPITAL.finditer(text):
            before = text[: match.start()].rstrip("“\"'‘«( ")
            if not before or before[-1] in ".!?:\n":
                continue  # the first word of a sentence
            word = re.sub(r"['’]s$", "", match.group(0)).strip(".'’-")
            parts = tokens(word)
            if len(word) < 2 or not parts or english.months(word):
                continue
            if foreign and all(p in _ENGLISH_WORDS for p in parts):
                continue
            if not all(p in words or p.rstrip("s") in words or f"{p}s" in words for p in parts):
                report.add("name_not_in_source", word)


def _quotes(draft: BaseDraft, source: Source, cfg: GuardConfig, report: GuardReport) -> None:
    declared = [(fold(q.text), q) for q in draft.quotes if q.text]
    for match in _QUOTED.finditer(draft.text):
        raw = next(g for g in match.groups() if g)
        span = fold(raw).strip(" .,")
        if has_name(span, source.text):
            continue  # a title in quotation marks, or the source's own words
        if not any(span in text or text in span for text, _ in declared):
            report.add("undeclared_quote", raw)
    for _, quote in declared:
        if window_similarity(quote.original, source.text) < cfg.quote_min_similarity:
            report.add("quote_not_in_source", quote.original or quote.text)


def release_date(draft: BaseDraft, source: Source, cfg: GuardConfig) -> PartialDate | None:
    """The release date when the source states it, else None. A missing year is never guessed."""
    r = draft.release
    if r is None or not r.evidence.strip():
        return None
    if window_similarity(r.evidence, source.text) < cfg.evidence_min_similarity:
        return None
    numbers = source.numbers(r.evidence)
    year = r.year if r.year is None or str(r.year) in source.numbers() else None
    if r.month is not None and r.month not in source.months(r.evidence):
        return None
    if r.day is not None and (r.month is None or str(r.day) not in numbers):
        return None
    if r.quarter is not None and (r.month is not None or str(r.quarter) not in numbers):
        return None
    if r.day is not None and r.month is not None:
        try:
            date(year or 2028, r.month, r.day)
        except ValueError:
            return None
    found = PartialDate(year, r.month, r.day, r.quarter if r.month is None else None)
    return found if found.shape else None


_CURRENCY = re.compile(r"US\$|[$€£¥₽]|\b(?:USD|EUR|GBP|JPY)\b|\b(?:dollars?|euros?|yen)\b", re.I)
_CURRENCIES = {"us$": "$", "usd": "$", "eur": "€", "gbp": "£", "jpy": "¥", "yen": "¥"}


def figures(
    draft: BaseDraft, source: Source, english: LanguageRules, cfg: GuardConfig
) -> dict[str, dict[str, Any]]:
    """kind → {value, currency}: the figures the source really states, the largest of each kind.
    They are only compared between outlets, so one that cannot be checked is simply dropped."""
    found: dict[str, dict[str, Any]] = {}
    for figure in draft.figures:
        if window_similarity(figure.evidence, source.text) < cfg.evidence_min_similarity:
            continue
        stated = source.numbers(figure.evidence)
        for q in english.quantities(figure.value):
            values = [v for v in q.values if v in stated]
            if q.percent or len(values) != 1:
                continue
            value = float(values[0])
            sign = _CURRENCY.search(figure.evidence)
            unit = sign.group(0).lower() if sign and figure.kind == "deal_value" else ""
            unit = "$" if unit.startswith("dollar") else "€" if unit.startswith("euro") else unit
            if figure.kind not in found or value > found[figure.kind]["value"]:
                found[figure.kind] = {"value": value, "currency": _CURRENCIES.get(unit, unit)}
    return found


LABELS_FA = {
    "number_not_in_source": "عدد در منبع نیست",
    "date_not_in_source": "تاریخ در منبع نیست",
    "name_not_in_source": "نام در منبع نیست",
    "platform_not_in_source": "پلتفرم در منبع نیست",
    "release_not_in_source": "تاریخ انتشار در منبع نیست",
    "undeclared_quote": "نقل‌قول بدون منبع",
    "quote_not_in_source": "نقل‌قول با منبع نمی‌خواند",
    "claim_without_evidence": "ادعای بدون شاهد",
    "evidence_not_in_source": "شاهد در منبع نیست",
    "rumor_as_fact": "شایعه مثل خبر قطعی نوشته شده",
    "not_english": "متن مبنا انگلیسی نیست",
    "forbidden_markup": "لینک یا نشانه‌گذاری غیرمجاز",
    "too_long": "طولانی",
    "empty": "خالی",
    "unsupported_claim": "ادعای تأییدنشده (بررسی AI)",
    "unsupported_statement": "جملهٔ بدون پشتوانه (بررسی AI)",
    "verification_unavailable": "بررسی دوم انجام نشد",
}


def describe(report: GuardReport, limit: int = 5) -> list[str]:
    """Persian one-liners for the review card."""
    lines = [f"{LABELS_FA.get(i.kind, i.kind)}: {i.detail}" for i in report.issues[:limit]]
    if len(report.issues) > limit:
        lines.append(f"… و {len(report.issues) - limit} مورد دیگر")
    return lines
