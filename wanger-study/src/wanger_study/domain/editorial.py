"""Where an item goes after its Persian text is ready, and why, in the owner's language. Pure.

What the screening held stays held whatever the AI answers. The AI can only add reasons.
"""

from __future__ import annotations

from wanger_study.config.models import AppConfig
from wanger_study.core.text import to_persian_digits
from wanger_study.domain.draft import Draft

GUARD_FAILED = "guard_failed"
INSUFFICIENT = "insufficient_information"
AI_SENSITIVE = "ai_immigration"
AI_DOUBTFUL = "ai_doubtful"
AI_FAILED = "ai_failed"
HUMAN_EDIT = "human_edit"


def reasons_to_hold(draft: Draft, *, guard_passed: bool) -> list[str]:
    """Why a text the screening let through still needs the owner; empty: it may go out."""
    checks = (
        (not guard_passed, GUARD_FAILED),
        (draft.visa_or_immigration, AI_SENSITIVE),
        (draft.doubtful, AI_DOUBTFUL),
        (draft.insufficient_information, INSUFFICIENT),
    )
    return [reason for applies, reason in checks if applies]


def join_reasons(*groups: str | None) -> str:
    """One status line without repetitions ("a; b")."""
    parts = [p.strip() for group in groups if group for p in group.split(";")]
    return "; ".join(dict.fromkeys(p for p in parts if p))


_REASONS_FA = {
    "category": "دستهٔ «{}» همیشه تأیید شما را می‌خواهد",
    "immigration": "به ویزا یا مهاجرت اشاره دارد ({})",
    "unofficial_source": "منبع رسمی نیست",
    "maybe_not_its_own_call": "شاید فراخوان خود این نهاد نباشد",
    "promo": "نشانهٔ تبلیغ یا وعده ({})",
    "promo_tag": "برچسب تبلیغ ({})",
    "promo_url": "نشانی تبلیغی ({})",
    "deadline_ambiguous": "تاریخ مبهم: {}",
    "deadline_no_year": "ددلاین بدون سال: {}",
    "deadline_no_day": "ددلاین بدون روز: {}",
    "deadline_invalid": "تاریخ ناممکن: {}",
    "deadline_unreadable": "ددلاین خوانده نشد: {}",
    "date_without_role": "معلوم نیست این تاریخ ددلاین است یا نه: {}",
    "deadline_changed": "ددلاین عوض شده {}",
    "deadline_changed_after_post": "ددلاینِ خبری که منتشر شده عوض شده؛ پست اصلاحی آماده است",
    "deadline_conflict": "ددلاینِ منبع دیگر فرق دارد {}",
    "same_opportunity": "همین فرصت قبلاً ثبت شده {}",
    "maybe_same": "شاید همان فرصتِ ثبت‌شده باشد {}",
    GUARD_FAILED: "متن فارسی از بررسی خودکار رد شد",
    INSUFFICIENT: "اطلاعات منبع کافی نیست",
    AI_SENSITIVE: "به نظر AI به ویزا یا مهاجرت مربوط است",
    AI_DOUBTFUL: "به نظر AI مشکوک است (تبلیغ، وعده یا پول پیش)",
    AI_FAILED: "AI نتوانست متن فارسی بسازد",
    HUMAN_EDIT: "متن را شما نوشتید؛ تأیید نهایی لازم است",
    "needs the owner's approval": "تأیید شما را می‌خواهد",
    "unclear deadline": "ددلاین روشن نیست",
}


def reasons_fa(reason: str | None, config: AppConfig) -> list[str]:
    out = []
    for part in (reason or "").split(";"):
        kind, _, detail = part.strip().partition(":")
        if not kind:
            continue
        if kind == "category" and (category := config.categories.get(detail)):
            detail = category.name_fa
        if detail.startswith("#"):
            detail = f"(خبر {to_persian_digits(detail)})"
        text = _REASONS_FA.get(kind)
        out.append(text.format(detail).strip() if text else part.strip())
    return list(dict.fromkeys(out))
