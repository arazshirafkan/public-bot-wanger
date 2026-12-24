"""The review card in the owner's private chat. Pure; every value escaped. Shows why the item needs
a human, what the guard found, and the exact post that would be published."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass

from wanger_study.core.telegram_html import esc, link, utf16_len
from wanger_study.core.text import to_persian_digits, truncate

PREVIEW_CHARS = 2500
#: Telegram's own limit, with room for the closing lines
MAX_DATES = 5


@dataclass(frozen=True, slots=True)
class ReviewCard:
    article_id: int
    reasons: Sequence[str]
    issues: Sequence[str]
    preview: str  # the post as it would be published
    persian: bool
    source_name: str
    category_fa: str
    original_title: str
    original_url: str
    deadlines: Sequence[str]  # the source's own sentences about the deadline
    others: Sequence[str] = ()  # what other sources say about the same opportunity


def _strip_tags(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def render_review_card(card: ReviewCard) -> str:
    blocks = [
        f"🧐 <b>بررسی خبر #{to_persian_digits(str(card.article_id))}</b>\n"
        f"منبع: {esc(card.source_name)} · {esc(card.category_fa)}\n"
        + "\n".join(f"• {esc(truncate(reason, 160))}" for reason in card.reasons)
    ]
    if card.issues:
        issues = "\n".join(f"• {esc(truncate(issue, 160))}" for issue in card.issues)
        blocks.append(f"⚠️ <b>ایرادهای بررسی خودکار</b>\n{issues}")
    if card.deadlines:
        lines = "\n".join(f"«{esc(truncate(d, 160))}»" for d in card.deadlines[:MAX_DATES])
        blocks.append(f"⏰ <b>جملهٔ منبع دربارهٔ ددلاین</b>\n{lines}")
    if card.others:
        lines = "\n".join(f"• {esc(truncate(o, 160))}" for o in card.others[:MAX_DATES])
        blocks.append(f"🔎 <b>منابع دیگرِ همین فرصت</b>\n{lines}")
    preview = card.preview
    if utf16_len(preview) > PREVIEW_CHARS:
        preview = esc(truncate(_strip_tags(preview), PREVIEW_CHARS))
    blocks.append(f"━━━ پیش‌نمایش پست ━━━\n{preview}")
    if not card.persian:
        blocks.append("متن فارسی ندارد؛ پست به زبان منبع می‌رود. با «✏️ ویرایش» فارسی بنویسید.")
    original = esc(truncate(card.original_title, 200))
    blocks.append(f"عنوان اصلی: {original}\n{link(card.original_url, 'متن منبع')}")
    blocks.append("دکمه‌ها در اجرای بعدی ربات خوانده می‌شوند (تا حدود ۳۰ دقیقه).")
    return "\n\n".join(blocks)
