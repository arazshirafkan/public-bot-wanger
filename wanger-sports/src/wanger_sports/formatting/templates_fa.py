"""Persian channel posts (spec C14) and the review card (spec C9). Pure; every value escaped.

Templates, chosen by the event type (Breaking is a flag, not a type, spec C4):
- normal   📰 title · summary · 📌 status · source · link · hashtags
- transfer 🔄 … + 📊 the C6 confidence level (🔴 rumour / 🟡 strong report / 🟢 agreement /
  🔵 official)
- result   ⚽ … + 🏆 the competition (the score is in the verified summary; Phase 4 adds data)
- injury   🏥 … + ⏳ return date, or «زمان بازگشت هنوز مشخص نیست.»
- breaking 🚨 in front of the title
Phase 3: «⚠️ گزارش‌های متفاوت» with each source's value (never a side picked); the number of
other independent sources; line-ups «🟢 ترکیب رسمی» only from an official source, else
«⚠️ ترکیب احتمالی»; 🔁 an update of a published story (sent as a reply to its post).

At most 3 hashtags. Too long for one message → the summary is shortened; the source and the link
are always kept.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_sports.domain.matches import NamedMatch, fa, tehran_time
from wanger_sports.domain.scoring import LABELS_FA
from wanger_sports.domain.text import to_persian_digits, truncate
from wanger_sports.domain.transfer import LEVEL_FA
from wanger_sports.domain.urls import domain_of
from wanger_sports.formatting.post import MAX_HASHTAGS, hashtag
from wanger_sports.formatting.telegram_html import esc, link, utf16_len

UNKNOWN_RETURN = "زمان بازگشت هنوز مشخص نیست."
INSUFFICIENT = "اطلاعات کافی برای تأیید این مورد وجود ندارد."
TRANSFER_EVENTS = frozenset({"transfer", "transfer_rumor"})
RESULT_EVENTS = frozenset({"match_result", "match_report"})
COMPETITION_EVENTS = frozenset(
    {"match_result", "match_report", "match_preview", "fixture", "lineup", "tournament_news"}
)


@dataclass(frozen=True, slots=True)
class FaPost:
    title: str
    summary: str
    source_name: str
    url: str
    event_type: str = "other"
    sport: str | None = None
    key_points: Sequence[str] = ()
    confidence_label: str | None = None  # confirmed | likely | preliminary | unconfirmed
    hashtags: Sequence[str] = ()
    transfer_level: str | None = None  # after domain.transfer.check (never the AI's raw level)
    competition_fa: str | None = None
    injury_return: str | None = None  # only when the source states it
    breaking: bool = False
    # ---- Phase 3
    other_sources: int = 0  # independent sources beyond this one (story)
    contradictions: Sequence[str] = ()  # contradiction_line() of each
    lineup_official: bool = False  # 🟢 only when the source is official (spec C6)
    update: bool = False  # an update of a published story (sent as a reply)
    # ---- Phase 5
    related: Sequence[tuple[str, str]] = ()  # (title, url) of related published stories


def template_of(post: FaPost) -> str:
    if post.event_type in TRANSFER_EVENTS:
        return "transfer"
    if post.event_type in RESULT_EVENTS:
        return "result"
    if post.event_type == "injury":
        return "injury"
    return "normal"


def _icon(post: FaPost) -> str:
    if post.breaking:
        return "🚨"
    return {
        "transfer": "🔄",
        "result": "⚽" if post.sport in (None, "football", "futsal") else "🏅",
        "injury": "🏥",
    }.get(template_of(post), "📰")


def _paragraphs(text: str) -> str:
    parts = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "\n\n".join(esc(p) for p in parts)


FIELD_FA = {
    "score": "نتیجه",
    "fee": "مبلغ",
    "contract_length": "مدت قرارداد",
    "expected_return": "زمان بازگشت",
    "suspension_length": "مدت محرومیت",
    "denial": "اصل خبر",
}


def contradiction_line(c: dict[str, str]) -> str:
    """«مبلغ: Sky Sports: 50m · BBC: 60m» (plain text; escaped where it is rendered)."""
    name = FIELD_FA.get(c.get("field", ""), c.get("field", ""))
    return (
        f"{name}: {c.get('a_source', '')}: {c.get('a_value', '')} · "
        f"{c.get('b_source', '')}: {c.get('b_value', '')}"
    )


def _tail(post: FaPost) -> list[str]:
    lines: list[str] = []
    kind = template_of(post)
    if post.event_type == "lineup":
        lines.append("🟢 ترکیب رسمی" if post.lineup_official else "⚠️ ترکیب احتمالی")
    if post.contradictions:
        lines.append(
            "⚠️ <b>گزارش‌های متفاوت</b>\n" + "\n".join(f"• {esc(c)}" for c in post.contradictions)
        )
    if kind == "transfer":
        level = post.transfer_level or "rumor"
        lines.append(f"📊 سطح اطمینان: {esc(LEVEL_FA.get(level, LEVEL_FA['rumor']))}")
    if post.competition_fa and post.event_type in COMPETITION_EVENTS:
        lines.append(f"🏆 {esc(post.competition_fa)}")
    if kind == "injury":
        lines.append(f"⏳ زمان بازگشت: {esc(post.injury_return or UNKNOWN_RETURN)}")
    for title, url in post.related[:2]:
        lines.append(f"📎 مرتبط: {link(url, truncate(title, 80))}")
    if post.confidence_label:
        lines.append(f"📌 وضعیت: {esc(LABELS_FA.get(post.confidence_label, '—'))}")
    source = esc(post.source_name)
    if post.other_sources > 0:
        extra = to_persian_digits(str(post.other_sources))
        source += f" (و {extra} منبع مستقل دیگر)"
    lines.append(f"📰 منبع: {source}")
    lines.append(f"🔗 {link(post.url, domain_of(post.url) or 'لینک خبر')}")
    return lines


def hashtags_line(tags: Sequence[str]) -> str:
    unique = list(dict.fromkeys(t for t in tags if t))[:MAX_HASHTAGS]
    return " ".join(h for h in (hashtag(t) for t in unique) if h)


def _assemble(post: FaPost, summary: str, points: Sequence[str]) -> str:
    title = f"{_icon(post)} <b>{esc(post.title)}</b>"
    if post.breaking:
        title = f"🚨 <b>فوری | {esc(post.title)}</b>"
    elif post.update:
        title = f"🔁 <b>به‌روزرسانی | {esc(post.title)}</b>"
    blocks = [title, _paragraphs(summary) or esc(INSUFFICIENT)]
    if points:
        blocks.append("\n".join(f"• {esc(p)}" for p in points))
    blocks.append("\n".join(_tail(post)))
    tags = hashtags_line(post.hashtags)
    if tags:
        blocks.append(tags)
    return "\n\n".join(blocks)


def render_fa_post(post: FaPost, limit: int = 4096) -> str:
    """One message, never longer than ``limit`` (UTF-16): the summary gives way first."""
    points = list(post.key_points)
    text = _assemble(post, post.summary, points)
    if utf16_len(text) <= limit:
        return text
    text = _assemble(post, post.summary, [])
    summary = post.summary
    while utf16_len(text) > limit and len(summary) > 40:
        summary = truncate(summary, int(len(summary) * 0.8))
        text = _assemble(post, summary, [])
    return text


# ------------------------------------------------------------------------------ review card


@dataclass(frozen=True, slots=True)
class ReviewCard:
    article_id: int
    reason: str  # Persian, from domain.editorial.reason_fa
    importance: int | None
    confidence: int | None
    confidence_label: str | None
    source_name: str
    sport_fa: str | None
    event_fa: str | None
    issues: Sequence[str]
    preview: str | None  # the post HTML as it would be published; None = no usable text
    original_title: str
    original_url: str
    transfer_note: str | None = None
    names_to_check: Sequence[str] = field(default_factory=tuple)
    contradictions: Sequence[str] = field(default_factory=tuple)


def _strip_tags(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def render_review_card(card: ReviewCard, preview_chars: int) -> str:
    def fa(value: int | None) -> str:
        return to_persian_digits(str(value)) if value is not None else "—"

    head = [
        f"🧐 <b>بررسی خبر #{fa(card.article_id)}</b>",
        f"دلیل: {esc(card.reason)}",
        f"اهمیت: {fa(card.importance)} · اطمینان: {fa(card.confidence)}"
        + (f" ({esc(LABELS_FA.get(card.confidence_label, ''))})" if card.confidence_label else ""),
        "منبع: "
        + esc(card.source_name)
        + (f" · {esc(card.sport_fa)}" if card.sport_fa else "")
        + (f" · {esc(card.event_fa)}" if card.event_fa else ""),
    ]
    if card.transfer_note:
        head.append(f"🔄 {esc(card.transfer_note)}")
    blocks = ["\n".join(head)]
    if card.issues:
        blocks.append(
            "⚠️ <b>مشکلات بررسی خودکار</b>\n" + "\n".join(f"• {esc(i)}" for i in card.issues)
        )
    if card.contradictions:
        blocks.append(
            "⚠️ <b>گزارش‌های متفاوت</b> (هیچ طرفی انتخاب نشده)\n"
            + "\n".join(f"• {esc(c)}" for c in card.contradictions)
        )
    if card.names_to_check:
        blocks.append(
            "🔤 <b>نام‌های تأییدنشده</b> (با /names بررسی کنید)\n"
            + "\n".join(f"• {esc(n)}" for n in card.names_to_check[:6])
        )
    original = f"عنوان اصلی: {esc(card.original_title[:200])}\n" + link(
        card.original_url, "منبع اصلی"
    )
    if card.preview is None:
        blocks.append(
            "متن فارسی آماده نیست. با «✏️ ویرایش» متن را بنویسید، یا رد کنید.\n" + original
        )
    else:
        preview = card.preview
        if utf16_len(preview) > preview_chars:
            preview = esc(truncate(_strip_tags(preview), preview_chars))
        blocks.append("━━━━━━ پیش‌نمایش ━━━━━━\n" + preview)
        blocks.append(original)
    blocks.append("دکمه‌ها در اجرای بعدی ربات خوانده می‌شوند (چند دقیقه).")
    return "\n\n".join(blocks)


# ------------------------------------------------------------------------------ Phase 4 data

DATA_SOURCE_NAME = "football-data.org"
DATA_SOURCE_URL = "https://www.football-data.org"


def render_result_post(match: NamedMatch, hashtags: Sequence[str] = ()) -> str:
    """⚽ نتیجهٔ نهایی from the data provider (no AI, nothing added: spec C7)."""
    score = f"{fa(match.home_score)} - {fa(match.away_score)}"
    blocks = [
        "⚽ <b>نتیجهٔ نهایی</b>",
        f"<b>{esc(match.home_fa)} {score} {esc(match.away_fa)}</b>",
        "\n".join(
            [
                f"🏆 {esc(match.competition_fa)}",
                f"📊 منبع داده: {link(DATA_SOURCE_URL, DATA_SOURCE_NAME)}",
            ]
        ),
    ]
    tags = hashtags_line(hashtags)
    if tags:
        blocks.append(tags)
    return "\n\n".join(blocks)


def render_fixtures(day_fa: str, matches: Sequence[NamedMatch], limit: int = 4096) -> str:
    """📅 today's matches, by competition, kick-off in Tehran time."""
    blocks = [f"📅 <b>بازی‌های امروز</b> — {esc(day_fa)}"]
    by_comp: dict[str, list[NamedMatch]] = {}
    for m in matches:
        by_comp.setdefault(m.competition_fa, []).append(m)
    for comp, items in by_comp.items():
        lines = [f"🏆 <b>{esc(comp)}</b>"]
        for m in sorted(items, key=lambda x: x.scheduled_at):
            lines.append(f"• {tehran_time(m.scheduled_at)} {esc(m.home_fa)} – {esc(m.away_fa)}")
        blocks.append("\n".join(lines))
    blocks.append(f"⏰ ساعت‌ها به وقت تهران · 📊 {link(DATA_SOURCE_URL, DATA_SOURCE_NAME)}")
    text = "\n\n".join(blocks)
    while utf16_len(text) > limit and len(blocks) > 2:
        blocks.pop(-2)
        text = "\n\n".join(blocks)
    return text


def render_standings(competition_fa: str, rows: Sequence[dict[str, object]], top: int = 20) -> str:
    lines = [f"📋 <b>جدول {esc(competition_fa)}</b>", "رتبه · تیم · بازی · امتیاز"]
    for row in rows[:top]:
        name = str(row.get("name_fa") or row.get("team") or "")
        lines.append(
            f"{fa(row.get('position', ''))}. {esc(name)} · {fa(row.get('played', 0))} · "
            f"<b>{fa(row.get('points', 0))}</b>"
        )
    lines.append(f"📊 {link(DATA_SOURCE_URL, DATA_SOURCE_NAME)}")
    return "\n".join(lines)


def render_daily_digest(
    day_fa: str,
    sections: Sequence[tuple[str, str, Sequence[tuple[str, str | None]]]],
    channel_tag: str = "WangerSports",
    limit: int = 4096,
) -> str:
    """🗞 Wanger Sports Daily: ``sections`` = (emoji, sport name, [(title, link)]) from posts
    already published (Phase 6)."""
    blocks = [f"🗞 <b>Wanger Sports Daily</b> — {esc(day_fa)}", "مهم‌ترین خبرهای ورزشی امروز:"]
    for icon, name, items in sections:
        lines = [f"{icon} <b>{esc(name)}</b>"]
        for title, url in items:
            lines.append(f"• {link(url, title) if url else esc(title)}")
        blocks.append("\n".join(lines))
    blocks.append(hashtags_line([channel_tag, "خلاصه_روز"]))
    text = "\n\n".join(blocks)
    while utf16_len(text) > limit and len(blocks) > 3:
        blocks.pop(-2)
        text = "\n\n".join(blocks)
    return text


def render_weekly_digest(
    week_fa: str, items: Sequence[tuple[str, str, str | None]], limit: int = 4096
) -> str:
    """📆 the week's top stories: (emoji, title, link)."""
    blocks = [f"📆 <b>مرور هفته در Wanger Sports</b> — {esc(week_fa)}"]
    lines = []
    for n, (icon, title, url) in enumerate(items, 1):
        shown = link(url, title) if url else esc(title)
        lines.append(f"{fa(n)}. {icon} {shown}")
    blocks.append("\n".join(lines))
    blocks.append(hashtags_line(["WangerSports", "مرور_هفته"]))
    text = "\n\n".join(blocks)
    while utf16_len(text) > limit and len(lines) > 1:
        lines.pop()
        blocks[1] = "\n".join(lines)
        text = "\n\n".join(blocks)
    return text
