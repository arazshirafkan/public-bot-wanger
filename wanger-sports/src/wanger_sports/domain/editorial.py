"""Where a prepared item goes next (spec C9). Pure: every rule is unit-tested.

The order matters: the safety reasons win over the publish mode.
"""

from __future__ import annotations

from dataclasses import dataclass

from wanger_sports.config.models import NEVER_AUTO_BELOW, EditorialFile
from wanger_sports.domain.enums import ArticleStatus
from wanger_sports.domain.keywords import KeywordMatcher
from wanger_sports.domain.text import normalize_for_match


@dataclass(frozen=True, slots=True)
class Route:
    status: ArticleStatus
    reason: str


def sensitive_reasons(
    editorial: EditorialFile, *, event_type: str, importance: int, source_text: str
) -> list[str]:
    reasons: list[str] = []
    if event_type in {e.value for e in editorial.sensitive.event_types}:
        reasons.append(f"event:{event_type}")
    if importance >= editorial.sensitive.importance_at_least:
        reasons.append("very_important")
    words = KeywordMatcher(editorial.sensitive.keywords).find(normalize_for_match(source_text))
    if words:
        reasons.append("keywords:" + ",".join(words[:3]))
    return reasons


def route(
    *,
    editorial: EditorialFile,
    event_type: str,
    guard_passed: bool,
    insufficient: bool,
    sensitive: list[str],
    confidence: int,
    importance: int,
    contradicted: bool = False,
) -> Route:
    if not guard_passed:
        return Route(ArticleStatus.PENDING_REVIEW, "guard_failed")
    if insufficient:
        return Route(ArticleStatus.PENDING_REVIEW, "insufficient_information")
    if contradicted:  # Phase 3: sources disagree — never pick a side automatically (spec A6)
        return Route(ArticleStatus.PENDING_REVIEW, "contradiction")
    if sensitive:
        return Route(ArticleStatus.PENDING_REVIEW, "sensitive:" + ";".join(sensitive))
    if confidence < NEVER_AUTO_BELOW:
        return Route(ArticleStatus.PENDING_REVIEW, "low_confidence")
    mode = editorial.mode_for(event_type)
    if mode == "manual":
        return Route(ArticleStatus.HELD, "manual_mode")
    if mode == "semi":
        return Route(ArticleStatus.PENDING_REVIEW, "semi_auto")
    auto = editorial.auto_publish
    if confidence < auto.min_confidence or importance < auto.min_importance:
        return Route(ArticleStatus.PENDING_REVIEW, "below_auto_threshold")
    return Route(ArticleStatus.QUEUED, "auto")


REASONS_FA = {
    "guard_failed": "بررسی دقت رد شد",
    "insufficient_information": "اطلاعات کافی نیست",
    "low_confidence": "اطمینان کم",
    "semi_auto": "حالت نیمه‌خودکار",
    "manual_mode": "حالت دستی",
    "below_auto_threshold": "زیر آستانهٔ انتشار خودکار",
    "human_edit": "ویرایش انسانی (نیاز به تأیید)",
    "very_important": "خبر بسیار مهم",
    "contradiction": "⚠️ گزارش‌های متفاوت بین منابع",
}
EVENT_FA = {
    "transfer_rumor": "شایعهٔ نقل‌وانتقال",
    "death_obituary": "درگذشت",
    "suspension": "محرومیت",
    "injury": "خبر پزشکی/مصدومیت",
    "legal_disciplinary": "حقوقی/انضباطی",
}


def reason_fa(reason: str | None) -> str:
    """The review card's "why" line, in Persian."""
    if not reason:
        return "—"
    if reason.startswith("rule:"):
        return "قاعدهٔ سردبیری: " + reason.removeprefix("rule:").replace(",", "، ")
    if reason.startswith("sensitive:"):
        parts = []
        for part in reason.removeprefix("sensitive:").split(";"):
            if part.startswith("event:"):
                event = part.removeprefix("event:")
                parts.append(EVENT_FA.get(event, event))
            elif part.startswith("keywords:"):
                parts.append("واژه‌های حساس: " + part.removeprefix("keywords:"))
            else:
                parts.append(REASONS_FA.get(part, part))
        return "حساس — " + "، ".join(parts)
    return REASONS_FA.get(reason, reason)
