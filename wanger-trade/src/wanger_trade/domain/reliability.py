"""A suggested change to a source's reliability. Pure, and only a suggestion: it is shown in
/sources, and ``reliability_score`` stays the owner's decision in config/sources.yaml.

Only what a human decided counts: approved and rejected cards of the last 30 days."""

from __future__ import annotations

MIN_DECIDED = 10  # too few decisions: no suggestion


def suggest(reliability: int, approved: int, rejected: int) -> str | None:
    decided = approved + rejected
    if decided < MIN_DECIDED:
        return None
    share = rejected / decided
    if share >= 0.3 and reliability > 20:
        return f"پیشنهاد: اعتبار ۱۰ امتیاز کمتر ({round(share * 100)}٪ خبرهایش را رد کرده‌اید)"
    if rejected == 0 and decided >= 2 * MIN_DECIDED and reliability < 80:
        return "پیشنهاد: اعتبار ۵ امتیاز بیشتر (هیچ خبرش را رد نکرده‌اید)"
    return None
