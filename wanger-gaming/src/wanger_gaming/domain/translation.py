"""Checks of one translation against the English base text. Deterministic, no AI. Pure.

'' = may go on to the AI check and be published, else the reason. A rejected translation stops only
its own language.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from wanger_gaming.config.models import GuardConfig
from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.languages import (
    LanguageRules,
    fold,
    forbidden_markup,
    known_values,
    squeeze,
    versions_in,
)
from wanger_gaming.domain.names import LocalName, has_name

_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'’&.\-]+")


@dataclass(frozen=True, slots=True)
class BaseText:
    title: str
    summary: str
    certainty: Certainty
    #: official names in the text that every language keeps
    names: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.summary}"


def check(
    base: BaseText,
    title: str,
    summary: str,
    *,
    target: LanguageRules,
    english: LanguageRules,
    cfg: GuardConfig,
    local_names: Sequence[LocalName] = (),
) -> str:
    text = f"{title}\n{summary}"
    local = [n for n in local_names if n.language == target.code]
    if not title.strip() or not summary.strip():
        return "empty"
    if (
        len(title) > cfg.max_title_chars * cfg.translation_growth
        or len(summary) > cfg.max_summary_chars * cfg.translation_growth
    ):
        return "too_long"
    if bad := forbidden_markup(text):
        return f"forbidden_markup: {bad}"
    for reason in (
        _language(base, title, text, target, english),
        _numbers(base, text, target, english, cfg),
        _dates(base, text, target, english),
        _names(base, text, target, cfg, local),
        _certainty(base, title, summary, target, english),
    ):
        if reason:
            return reason
    return ""


def _language(
    base: BaseText, title: str, text: str, target: LanguageRules, english: LanguageRules
) -> str:
    own = text
    for name in sorted(base.names, key=len, reverse=True):  # Latin names do not count
        own = re.sub(re.escape(name), " ", own, flags=re.IGNORECASE)
    if reason := target.foreign_reason(own):
        return f"wrong_language: {reason}"
    if target.cfg.common_words and english.common_count(own) > target.common_count(own):
        return "wrong_language: looks like English"
    if fold(title) == fold(base.title) and english.common_count(title) >= 2:
        return "wrong_language: the title is not translated"
    return ""


def _numbers(
    base: BaseText, text: str, target: LanguageRules, english: LanguageRules, cfg: GuardConfig
) -> str:
    versions = [v for v in versions_in(base.text) if v in fold(text)]
    wanted = english.quantities(base.text, versions=versions)
    allowed = known_values(wanted) | english.number_words(base.text) | {"1"}
    written = target.quantities(text, versions=versions)
    base_percents = known_values(q for q in wanted if q.percent)
    for q in written:
        if not any(option <= allowed for option in q.options):
            return f"new_number: {q.text}"
        if q.percent and not q.values & base_percents:
            return f"new_number: {q.text}%"
    present = known_values(written) | target.number_words(text)
    percents = known_values(q for q in written if q.percent)
    for q in wanted:
        if max(float(v) for v in _numeric(q.values)) < cfg.keep_numbers_from and not q.percent:
            continue
        if not any(option <= present for option in q.options):
            return f"missing_number: {q.text}"
        if q.percent and not q.values & percents:
            return f"missing_number: {q.text}%"
    missing_versions = [v for v in versions_in(base.text) if v not in fold(text)]
    return f"missing_number: {missing_versions[0]}" if missing_versions else ""


def _numeric(values: frozenset[str]) -> list[str]:
    """A literal version ("1.2.3") counts as a big number: it must be kept."""
    return [v if v.count(".") <= 1 and re.fullmatch(r"[\d.]+", v) else "1000000" for v in values]


def _dates(base: BaseText, text: str, target: LanguageRules, english: LanguageRules) -> str:
    wanted, written = english.months(base.text), target.months(text)
    if wanted != written:
        return f"changed_date: months {sorted(wanted)} became {sorted(written)}"
    return ""


def _names(
    base: BaseText, text: str, target: LanguageRules, cfg: GuardConfig, local: list[LocalName]
) -> str:
    folded = fold(text)
    for name in base.names:
        if not has_name(name, base.text) or has_name(name, text):
            continue
        accepted = [
            entry.local
            for entry in local
            if any(has_name(s, name) for s in entry.spellings) and fold(entry.local) in folded
        ]
        if not accepted:
            return f"name_changed: {name}"
    if target.cfg.script != "latin":
        known = squeeze(base.text)
        words = {squeeze(w) for w in _LATIN_WORD.findall(base.text)}
        for word in _LATIN_WORD.findall(text):
            short = squeeze(word)
            if len(short) < 2 or short in words or short in cfg.allowed_latin:
                continue
            if len(short) < 4 or short not in known:
                return f"new_name: {word}"
    return ""


def _certainty(
    base: BaseText, title: str, summary: str, target: LanguageRules, english: LanguageRules
) -> str:
    """A rumour stays a rumour: where the base text hedges, the translation must hedge too, and it
    must not say "officially" or "confirmed" on its own."""
    if base.certainty is not Certainty.RUMOR:
        return ""
    if not target.hedges.find(f"{title}\n{summary}"):
        return "certainty_raised: no word of doubt"
    if english.hedges.find(base.title) and not target.hedges.find(title):
        return "certainty_raised: the title states a rumour as a fact"
    if not english.certain.find(base.text) and (
        words := target.certain.find(f"{title}\n{summary}")
    ):
        return f"certainty_raised: {words[0]}"
    return ""


REASONS_FA = {
    "empty": "خالی",
    "too_long": "طولانی",
    "forbidden_markup": "لینک غیرمجاز",
    "wrong_language": "زبان اشتباه",
    "new_number": "عدد تازه",
    "missing_number": "عدد جاافتاده",
    "changed_date": "تاریخ عوض شده",
    "name_changed": "نام رسمی عوض شده",
    "new_name": "نام تازه",
    "certainty_raised": "شایعه قطعی شده",
    "ai_check": "رد در بررسی AI",
    "no_answer": "مدل ترجمه نداد",
    "by_admin": "به دستور ادمین",
}


def reason_fa(reason: str | None) -> str:
    kind, _, detail = (reason or "").partition(": ")
    return REASONS_FA.get(kind, kind) + (f" ({detail})" if detail else "")
