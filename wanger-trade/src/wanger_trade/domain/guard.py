"""Hallucination guard, layer 1: deterministic, cheap, mandatory. No AI involved. The general part
(from the reference bots' core); numbers, directions, causes … are in ``finance_guard.py``.

Every check compares the Persian draft with the SOURCE text the AI was given:
- every Latin-script name in the Persian text, and every declared entity, must be in the source;
- every «quotation» must be declared, and its original must be (nearly) verbatim in the source;
- every claim must carry evidence that is (nearly) verbatim in the source;
- a name in the verified glossary must be written with its verified Persian spelling;
- the text must be Persian, within limits, and free of links, mentions and markup.

Any issue means: one rewrite without the unsupported parts, then a human. Never published as is.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from wanger_trade.config.models import GuardConfig
from wanger_trade.domain.summary import SummaryDraft
from wanger_trade.domain.text import detect_language, normalize_for_match, tokens

_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9.'’&\-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9.'’&\-]*)*")
_QUOTED = re.compile(r"«([^»]{2,})»|“([^”]{2,})”|\"([^\"]{2,})\"")
_LINK = re.compile(r"(?:https?://|www\.)\S+|(?<!\w)@\w{3,}|<[a-zA-Z/][^>]*>", re.IGNORECASE)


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

    def extend(self, other: GuardReport) -> None:
        for issue in other.issues:
            self.add(issue.kind, issue.detail)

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


# ------------------------------------------------------------------ similarity


def _phrase(text: str) -> str:
    return " " + " ".join(tokens(text)) + " "


def window_similarity(needle: str, haystack: str) -> float:
    """How well ``needle`` appears as one contiguous passage of ``haystack`` (0..1).
    Normalized tokens, so punctuation, case, ZWNJ and Arabic/Persian letter forms do not matter."""
    words = tokens(needle)
    hay = tokens(haystack)
    if not words or not hay:
        return 0.0
    if _phrase(needle) in _phrase(haystack):
        return 1.0
    size = len(words)
    best = 0.0
    for start in range(0, max(1, len(hay) - size + 1)):
        window = hay[start : start + size + max(1, size // 5)]
        ratio = SequenceMatcher(None, words, window, autojunk=False).ratio()
        if ratio > best:
            best = ratio
            if best >= 0.99:
                break
    return best


def _contains_name(name: str, source_phrase: str) -> bool:
    words = tokens(name)
    return bool(words) and (" " + " ".join(words) + " ") in source_phrase


# ------------------------------------------------------------------ the guard


def check(
    draft: SummaryDraft,
    source: str,
    cfg: GuardConfig,
    verified_names: Mapping[str, str] | None = None,
    symbols: Collection[str] = (),
) -> GuardReport:
    """``source``: the text the AI was given. ``verified_names``: original name (normalized with
    ``normalize_for_match``) → its human-verified Persian spelling. ``symbols``: the
    symbols of the assets the source names ("Bitcoin" allows "BTC")."""
    report = GuardReport()
    source_phrase = _phrase(source)
    _check_shape(draft, cfg, report)
    _check_latin(draft, source_phrase, symbols, report)
    _check_entities(draft, source_phrase, report)
    _check_quotes(draft, source, cfg, report)
    _check_claims(draft, source, cfg, report)
    if verified_names:
        _check_glossary(draft, verified_names, report)
    return report


def _check_shape(draft: SummaryDraft, cfg: GuardConfig, report: GuardReport) -> None:
    if not draft.title:
        report.add("empty", "title")
    if not draft.summary:
        report.add("empty", "summary")
    if len(draft.title) > cfg.max_title_chars:
        report.add("too_long", f"title {len(draft.title)} chars")
    if len(draft.summary) > cfg.max_summary_chars:
        report.add("too_long", f"summary {len(draft.summary)} chars")
    whole = "\n".join(draft.texts())
    if whole.strip() and detect_language(whole) != "fa":  # Persian vs Arabic: judged on all text
        report.add("not_persian", whole[:60])
    for text in draft.texts():
        if detect_language(text) == "en":  # any part mostly in Latin script
            report.add("not_persian", text[:60])
        match = _LINK.search(text)
        if match:
            report.add("forbidden_markup", match.group(0))


def _check_latin(
    draft: SummaryDraft, source_phrase: str, symbols: Collection[str], report: GuardReport
) -> None:
    for text in draft.texts():
        for match in _LATIN.finditer(text):
            name = match.group(0).strip(" .'’-")
            if len(name) < 2 or name in symbols:
                continue
            if not _contains_name(name, source_phrase):
                report.add("name_not_in_source", name)


def _check_entities(draft: SummaryDraft, source_phrase: str, report: GuardReport) -> None:
    body = normalize_for_match(" ".join(draft.texts()))
    for entity in draft.entities:
        used = normalize_for_match(entity.fa) in body if entity.fa else True
        if used and not _contains_name(entity.original, source_phrase):
            report.add("name_not_in_source", entity.original or entity.fa)


def _check_quotes(draft: SummaryDraft, source: str, cfg: GuardConfig, report: GuardReport) -> None:
    declared = [(normalize_for_match(q.fa), q) for q in draft.quotes]
    for text in draft.texts():
        for match in _QUOTED.finditer(text):
            span = normalize_for_match(next(g for g in match.groups() if g))
            if not any(span and (span in fa or fa in span) for fa, _ in declared if fa):
                report.add("undeclared_quote", span[:80])
    for _, quote in declared:
        if window_similarity(quote.original, source) < cfg.quote_min_similarity:
            report.add("quote_not_in_source", quote.original[:80])


def _check_claims(draft: SummaryDraft, source: str, cfg: GuardConfig, report: GuardReport) -> None:
    for claim in draft.claims:
        if not claim.evidence.strip():
            report.add("claim_without_evidence", claim.text[:80])
        elif window_similarity(claim.evidence, source) < cfg.evidence_min_similarity:
            report.add("evidence_not_in_source", claim.evidence[:80])


def _check_glossary(draft: SummaryDraft, verified: Mapping[str, str], report: GuardReport) -> None:
    """A verified Persian spelling is mandatory."""
    body = normalize_for_match(" ".join(draft.texts()))
    for entity in draft.entities:
        expected = verified.get(normalize_for_match(entity.original))
        if expected is None:
            continue
        if normalize_for_match(entity.fa) != normalize_for_match(expected) or (
            entity.fa and normalize_for_match(expected) not in body
        ):
            report.add("glossary_mismatch", f"{entity.original}: «{expected}», not «{entity.fa}»")


def unsupported_parts(report: GuardReport) -> list[str]:
    """What the rewrite must remove, in plain words for the prompt."""
    return [f"{i.kind}: {i.detail}" for i in report.issues]


def describe(report: GuardReport, limit: int = 5) -> list[str]:
    """Persian one-liners for the review card."""
    labels = {
        "number_not_in_source": "عدد در منبع نیست",
        "scale_changed": "میلیون/میلیارد جابه‌جا شده",
        "unit_changed": "واحد عدد عوض شده",
        "unit_missing": "واحد عدد افتاده",
        "direction_reversed": "جهت (افزایش/کاهش) برعکس است",
        "direction_not_in_source": "جهت در منبع نیست",
        "term_reversed": "معنی برعکس شده",
        "sign_lost": "علامت منفی افتاده",
        "sign_added": "علامت منفی در منبع نیست",
        "figure_role": "واقعی/پیش‌بینی/قبلی جابه‌جا شده",
        "period_changed": "عدد مال ماه دیگری است",
        "figure_format": "عدد نامعتبر در سطر داده",
        "asset_not_in_source": "دارایی در منبع نیست",
        "asset_swapped": "عدد به دارایی دیگری نسبت داده شده",
        "cause_not_in_source": "علت در منبع نیست",
        "cause_without_evidence": "علت بدون شاهد",
        "certainty_raised": "قطعی‌تر از منبع",
        "forbidden_phrase": "عبارت سیگنال/وعدهٔ سود",
        "promotion": "عبارت تبلیغاتی",
        "allegation_added": "اتهامی که در منبع نیست",
        "opinion_without_speaker": "نظر بدون نام گوینده",
        "language_unsupported": "زبان منبع قابل بررسی نیست",
        "name_not_in_source": "نام در منبع نیست",
        "undeclared_quote": "نقل‌قول بدون منبع",
        "quote_not_in_source": "نقل‌قول با منبع نمی‌خواند",
        "claim_without_evidence": "ادعای بدون شاهد",
        "evidence_not_in_source": "شاهد در منبع نیست",
        "not_persian": "متن فارسی نیست",
        "forbidden_markup": "لینک/نشانه‌گذاری غیرمجاز",
        "too_long": "طولانی",
        "empty": "خالی",
        "unsupported_claim": "ادعای تأییدنشده (بررسی AI)",
        "unsupported_statement": "جملهٔ بدون پشتوانه (بررسی AI)",
        "glossary_mismatch": "املای نام با واژه‌نامه نمی‌خواند",
        "verification_unavailable": "بررسی دوم انجام نشد",
    }
    lines = [f"{labels.get(i.kind, i.kind)}: {i.detail}" for i in report.issues[:limit]]
    if len(report.issues) > limit:
        lines.append(f"… و {len(report.issues) - limit} مورد دیگر")
    return lines
