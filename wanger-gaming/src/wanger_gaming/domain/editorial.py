"""Where a prepared item goes next. Pure. Safety reasons always win over the publish mode."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from wanger_gaming.config.models import NEVER_AUTO_BELOW, EditorialFile
from wanger_gaming.domain.enums import ALWAYS_SENSITIVE, ArticleStatus, EventType
from wanger_gaming.domain.rules import Verdict


@dataclass(frozen=True, slots=True)
class Route:
    status: ArticleStatus
    reason: str


def sensitive_reasons(
    editorial: EditorialFile,
    *,
    events: Sequence[EventType],
    rules_reason: str,
    rumor: bool,
    accusation: bool,
) -> list[str]:
    """Why a human must decide. ``rules_reason``: what the keyword rules found; ``events``: the
    event types of the rules and of the AI. Either one is enough."""
    reasons = []
    if rules_reason.startswith("sensitive:"):
        reasons.append(rules_reason.removeprefix("sensitive:"))
    sensitive = ALWAYS_SENSITIVE | set(editorial.extra_sensitive)
    reasons += [e.value for e in events if e in sensitive]
    if rumor:
        reasons.append(EventType.RUMOR_LEAK.value)
    if accusation:
        reasons.append("accusation")
    return list(dict.fromkeys(reasons))


def route(
    *,
    editorial: EditorialFile,
    event: EventType,
    guard_passed: bool,
    insufficient: bool,
    sensitive: list[str],
    confidence: int,
    importance: int,
    story_notes: Sequence[str] = (),
    rule: Verdict | None = None,
) -> Route:
    review = ArticleStatus.PENDING_REVIEW
    if not guard_passed:
        return Route(review, "guard_failed")
    if insufficient:
        return Route(review, "insufficient_information")
    if sensitive:
        return Route(review, "sensitive:" + ",".join(sensitive))
    if story_notes:  # sources disagree, or the story is known as a rumour
        return Route(review, story_notes[0])
    if confidence < NEVER_AUTO_BELOW:
        return Route(review, "low_confidence")
    if rule is not None and rule.action == "review":
        return Route(review, f"rule:{rule.rule}")
    if rule is not None and rule.action == "hold":
        return Route(ArticleStatus.HELD, f"rule:{rule.rule}")
    mode = editorial.mode_for(event)
    if mode == "manual":
        return Route(ArticleStatus.HELD, "manual_mode")
    if mode == "semi":
        return Route(review, "semi_auto")
    auto = editorial.auto_publish
    if confidence < auto.min_confidence or importance < auto.min_importance:
        return Route(review, "below_auto_threshold")
    return Route(ArticleStatus.QUEUED, "auto")


REASONS_FA = {
    "guard_failed": "بررسی دقت رد شد",
    "insufficient_information": "اطلاعات کافی نیست",
    "low_confidence": "اطمینان کم",
    "semi_auto": "حالت نیمه‌خودکار",
    "manual_mode": "حالت دستی",
    "below_auto_threshold": "زیر آستانهٔ انتشار خودکار",
    "human_edit": "ویرایش انسانی (نیاز به تأیید)",
    "being_edited": "در حال ویرایش",
    "contradiction": "منابع با هم اختلاف دارند",
    "known_rumor": "این ماجرا تا حالا شایعه بوده و منبع رسمی تأییدش نکرده",
    "story_rejected": "همین ماجرا قبلاً رد شده",
    "split": "جدا شده از یک ماجرای دیگر",
    "rule": "قاعدهٔ شما",
    "daily_limit": "سقف روزانهٔ این نوع خبر",
    "ai_failed": "AI متن مبنا را نساخت",
}
EVENT_FA = {
    "announcement": "معرفی",
    "release": "انتشار",
    "release_date": "تاریخ انتشار",
    "delay": "تأخیر",
    "cancellation": "لغو",
    "update_patch": "آپدیت",
    "dlc": "محتوای اضافی",
    "trailer": "تریلر",
    "review_roundup": "جمع‌بندی نقدها",
    "free_game": "بازی رایگان",
    "sale": "تخفیف",
    "hardware": "سخت‌افزار",
    "subscription": "اشتراک",
    "studio_business": "کسب‌وکار استودیو",
    "acquisition": "خرید شرکت",
    "layoffs": "تعدیل نیرو",
    "server_shutdown": "خاموشی سرور",
    "esports": "ورزش الکترونیک",
    "rumor_leak": "شایعه یا لو رفته",
    "legal": "حقوقی",
    "security_breach": "نفوذ امنیتی",
    "obituary": "درگذشت",
    "accusation": "اتهام",
    "other": "دیگر",
}


def reason_fa(reason: str | None) -> str:
    if not reason:
        return "—"
    if reason.startswith("sensitive:"):
        parts = reason.removeprefix("sensitive:").split(",")
        return "حساس — " + "، ".join(EVENT_FA.get(p, p) for p in parts)
    kind, _, detail = reason.partition(":")
    return REASONS_FA.get(kind, kind) + (f" ({detail.strip()})" if detail.strip() else "")
