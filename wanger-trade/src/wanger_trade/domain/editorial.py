"""Where a prepared item goes next. Pure: every rule is unit-tested.

The order matters: the safety reasons win over the publish mode.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from wanger_trade.config.models import NEVER_AUTO_BELOW, EditorialFile, EventsFile
from wanger_trade.domain.enums import OFFICIAL_FACTS, ArticleStatus, EventType


@dataclass(frozen=True, slots=True)
class Route:
    status: ArticleStatus
    reason: str


def final_event(rules: str | None, ai: str, *, official: bool) -> EventType:
    """The rules' type stands; the AI fills in what they could not tell, and it may only make an
    item MORE sensitive. An institution's own decision or data stays what it is."""
    known = EventType(rules) if rules else EventType.OTHER
    proposed = EventType(ai)
    if official and known in OFFICIAL_FACTS:
        return known
    return proposed if known is EventType.OTHER else known


def sensitive_reasons(
    editorial: EditorialFile,
    *,
    held_for: Sequence[str],
    event: EventType,
    ai_event: str,
    official: bool,
) -> list[str]:
    """``held_for``: the screening's hold reasons (they come from the source text itself)."""
    reasons = dict.fromkeys(held_for)
    seen = {event} if official and event in OFFICIAL_FACTS else {event, EventType(ai_event)}
    for kind in sorted(seen & set(editorial.review_events)):
        reasons.setdefault(f"event:{kind.value}", None)
    return list(reasons)


def route(
    *,
    editorial: EditorialFile,
    event: EventType,
    guard_passed: bool,
    insufficient: bool,
    sensitive: Sequence[str],
    confidence: int,
    importance: int,
    contradicted: bool = False,
) -> Route:
    if not guard_passed:
        return Route(ArticleStatus.PENDING_REVIEW, "guard_failed")
    if contradicted:  # sources disagree: never pick a side automatically
        return Route(ArticleStatus.PENDING_REVIEW, "contradiction")
    if sensitive:
        return Route(ArticleStatus.PENDING_REVIEW, "sensitive:" + ";".join(sensitive))
    if insufficient:
        return Route(ArticleStatus.PENDING_REVIEW, "insufficient_information")
    if confidence < NEVER_AUTO_BELOW:
        return Route(ArticleStatus.PENDING_REVIEW, "low_confidence")
    if editorial.mode_for(event) == "semi":
        return Route(ArticleStatus.PENDING_REVIEW, "semi_auto")
    auto = editorial.auto_publish
    if confidence < auto.min_confidence or importance < auto.min_importance:
        return Route(ArticleStatus.PENDING_REVIEW, "below_auto_threshold")
    return Route(ArticleStatus.QUEUED, "auto")


REASONS_FA = {
    "guard_failed": "بررسی دقت رد شد",
    "contradiction": "⚠️ گزارش‌های متفاوت بین منبع‌ها",
    "contradiction_settled": "گزارش مخالف را رد کردید؛ این یکی تأیید شما را می‌خواهد",
    "insufficient_information": "اطلاعات منبع کافی نیست",
    "low_confidence": "اطمینان کم",
    "semi_auto": "این نوع خبر تأیید شما را می‌خواهد",
    "below_auto_threshold": "زیر آستانهٔ انتشار خودکار",
    "human_edit": "ویرایش انسانی (نیاز به تأیید)",
    "no_persian_text": "متن فارسی ندارد",
}
_PARTS_FA = {
    "allegation": "اتهام",
    "forbidden": "لحن سیگنال",
    "promo": "نشانهٔ تبلیغ",
    "promo_tag": "نشانهٔ تبلیغ",
    "promo_url": "نشانهٔ تبلیغ",
}


def reason_fa(reason: str | None, events: EventsFile) -> str:
    """The review card's "why" line, in Persian."""
    if not reason:
        return "—"
    if reason.startswith("ai_failed"):
        return "AI نتوانست متن فارسی بسازد"
    if reason.startswith("rule:"):
        return f"قاعدهٔ سردبیری شما: {reason.removeprefix('rule:')}"
    if not reason.startswith("sensitive:"):
        return REASONS_FA.get(reason, reason)
    parts = []
    for part in reason.removeprefix("sensitive:").split(";"):
        kind, _, detail = part.strip().partition(":")
        if kind == "event":
            event = events.get(detail)
            parts.append(event.name_fa if event else detail)
        elif kind in _PARTS_FA:
            parts.append(f"{_PARTS_FA[kind]} ({detail})")
        else:
            parts.append(part)
    return "حساس — " + "، ".join(dict.fromkeys(parts))
