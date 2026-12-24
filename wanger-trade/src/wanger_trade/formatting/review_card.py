"""The review card in an admin's private chat. Pure; every value escaped. Shows why the item needs
a human, what the guards found, and the exact post that would be published."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_trade.domain.scoring import LABELS_FA
from wanger_trade.domain.text import to_persian_digits, truncate
from wanger_trade.formatting.telegram_html import esc, link, utf16_len


@dataclass(frozen=True, slots=True)
class ReviewCard:
    article_id: int
    reason: str  # Persian, from domain.editorial.reason_fa
    importance: int | None
    confidence: int | None
    confidence_label: str | None
    source_name: str
    market_fa: str | None
    event_fa: str | None
    issues: Sequence[str]
    preview: str | None  # the post as it would be published; None = no Persian text yet
    original_title: str
    original_url: str
    names_to_check: Sequence[str] = field(default_factory=tuple)
    rules: Sequence[str] = ()  # the owner's editorial rules that matched
    breaking: bool = False  # goes out as 🚨 if approved while it is fresh


def _strip_tags(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def render_review_card(card: ReviewCard, preview_chars: int) -> str:
    def fa(value: int | None) -> str:
        return to_persian_digits(str(value)) if value is not None else "—"

    about = [card.source_name, card.market_fa, card.event_fa]
    head = [
        f"🧐 <b>بررسی خبر #{fa(card.article_id)}</b>",
        f"دلیل: {esc(card.reason)}",
        f"اهمیت: {fa(card.importance)} · اطمینان: {fa(card.confidence)}"
        + (f" ({esc(LABELS_FA.get(card.confidence_label, ''))})" if card.confidence_label else ""),
        "منبع: " + " · ".join(esc(part) for part in about if part),
    ]
    if card.breaking:
        head.append("🚨 نامزد خبر فوری: اگر زود تأیید شود با نشان «فوری» می‌رود")
    if card.rules:
        head.append(f"📏 قاعده‌ها: {esc('، '.join(card.rules))}")
    blocks = ["\n".join(head)]
    if card.issues:
        blocks.append(
            "⚠️ <b>مشکلات بررسی خودکار</b>\n" + "\n".join(f"• {esc(i)}" for i in card.issues)
        )
    if card.names_to_check:
        blocks.append(
            "🔤 <b>نام‌های تأییدنشده</b> (با /names بررسی کنید)\n"
            + "\n".join(f"• {esc(n)}" for n in card.names_to_check[:6])
        )
    original = f"عنوان اصلی: {esc(card.original_title[:200])}\n" + link(
        card.original_url, "متن منبع"
    )
    if card.preview is None:
        blocks.append(
            "متن فارسی آماده نیست. با «✏️ ویرایش» متن را بنویسید، یا رد کنید.\n" + original
        )
    else:
        preview = card.preview
        if utf16_len(preview) > preview_chars:
            preview = esc(truncate(_strip_tags(preview), preview_chars))
        blocks += ["━━━━━━ پیش‌نمایش ━━━━━━\n" + preview, original]
    blocks.append("دکمه‌ها در اجرای بعدی ربات خوانده می‌شوند (چند دقیقه).")
    return "\n\n".join(blocks)
