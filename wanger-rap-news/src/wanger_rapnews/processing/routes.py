"""Routed channels' rules (Phase 6, docs/DECISIONS.md D-47, D-48) — pure: no I/O.

A routed channel takes copies of news already published in a main channel. Its rule: the scenes
whose news it takes and, optionally, conditions of which ANY one is enough — one of the
categories, breaking news («🚨»), or the event's importance (Phase 4) at least N. A rule with no
condition takes every news of its scenes.

A translated copy (the channel's language is not the news' own) is an AI text: it needs an
admin's ✅ when the news is sensitive, when the news itself waited for a human, or when the
post-check found anything (golden rule 8).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.enums import SENSITIVE_CATEGORIES, Category

#: ``/route <channel> categories`` words that clear the condition
NO_CONDITION_WORDS = frozenset({"all", "off", "none", "-", "همه", "خاموش", "هیچ"})
ON_WORDS = frozenset({"on", "yes", "true", "1", "روشن", "بله"})
OFF_WORDS = frozenset({"off", "no", "false", "0", "خاموش", "نه"})
#: why a copy matched (``route_copies.reason``)
MATCH_ALL = "all"


class RuleError(ValueError):
    """A Persian explanation for the admin."""


@dataclass(frozen=True, slots=True)
class Rule:
    scenes: tuple[str, ...]
    categories: tuple[str, ...] | None = None
    breaking: bool = False
    min_importance: int | None = None

    @property
    def has_condition(self) -> bool:
        return bool(self.categories) or self.breaking or self.min_importance is not None


def match(
    rule: Rule, *, scene: str, categories: Iterable[str], breaking: bool, importance: int | None
) -> str | None:
    """Why this item belongs in the channel (``all``, ``category:<c>``, ``breaking``,
    ``importance:<n>``) — None when it does not."""
    if scene not in rule.scenes:
        return None
    if not rule.has_condition:
        return MATCH_ALL
    if rule.categories:
        hit = sorted(set(categories) & set(rule.categories))
        if hit:
            return f"category:{hit[0]}"
    if rule.breaking and breaking:
        return "breaking"
    if (
        rule.min_importance is not None
        and importance is not None
        and importance >= rule.min_importance
    ):
        return f"importance:{importance}"
    return None


def item_categories(classification: Mapping[str, Any] | None) -> list[str]:
    """The keyword classifier's categories of an item (stored with it; never the AI's)."""
    return sorted(str(c) for c in (classification or {}).get("categories") or [])


def parse_categories(raw: str) -> tuple[str, ...] | None:
    """``album,ep single`` → the categories; ``all`` / ``off`` → None (no condition)."""
    words = [w.strip().lower() for w in raw.replace("،", ",").replace(",", " ").split()]
    words = [w for w in words if w]
    if not words:
        raise RuleError("دسته‌ها را بنویسید (مثلاً album,ep,single) یا all")
    if len(words) == 1 and words[0] in NO_CONDITION_WORDS:
        return None
    known = {c.value for c in Category}
    unknown = [w for w in words if w not in known]
    if unknown:
        raise RuleError(f"دستهٔ ناشناخته: {', '.join(unknown)}")
    return tuple(dict.fromkeys(words))


def parse_switch(raw: str) -> bool:
    word = raw.strip().lower()
    if word in ON_WORDS:
        return True
    if word in OFF_WORDS:
        return False
    raise RuleError("on یا off بنویسید")


def parse_importance(raw: str) -> int | None:
    """0–100, or ``off`` (no condition). Persian digits are fine."""
    word = raw.strip().lower().translate(_DIGITS)
    if word in NO_CONDITION_WORDS:
        return None
    # isascii: "²" is a digit to str.isdigit, but not to int()
    if not (word.isascii() and word.isdigit()) or not 0 <= int(word) <= 100:
        raise RuleError("اهمیت را با عددی از ۰ تا ۱۰۰ بنویسید (یا off)")
    return int(word)


def parse_scenes(raw: str, configured: Sequence[str]) -> tuple[str, ...]:
    """``fa,ru`` → the scenes (each a configured language)."""
    words = [w.strip().lower() for w in raw.replace("،", ",").replace(",", " ").split()]
    words = [w for w in words if w]
    if not words:
        raise RuleError("زبان صحنه‌ها را بنویسید (مثلاً fa,ru)")
    unknown = [w for w in words if w not in configured]
    if unknown:
        raise RuleError(
            f"زبان ناشناخته: {', '.join(unknown)} — زبان‌های تنظیم‌شده: {', '.join(configured)}"
        )
    return tuple(dict.fromkeys(words))


def copy_review_reasons(
    classification: Mapping[str, Any] | None,
    review: Mapping[str, Any] | None,
    text_reasons: Sequence[str],
) -> list[str]:
    """Why a translated copy waits for an admin (empty: it goes out by itself, D-48)."""
    reasons: list[str] = []
    data = classification or {}
    if data.get("sensitive"):
        reasons.append("sensitive")
    sensitive = {c.value for c in SENSITIVE_CATEGORIES}
    if sensitive & set(item_categories(data)):
        reasons.append("sensitive_category")
    if review:
        reasons.append("reviewed_news")
    reasons.extend(text_reasons)
    return list(dict.fromkeys(reasons))


def digest(*parts: str | None) -> str:
    """A short fingerprint (what a channel shows; what a translation was made from)."""
    h = hashlib.sha256()
    for part in parts:
        h.update((part or "").encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()[:32]


_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
