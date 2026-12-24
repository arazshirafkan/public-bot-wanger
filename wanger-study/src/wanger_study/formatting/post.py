"""The channel post. Every value from a feed is escaped; the link is an ``<a>`` only for http(s).

What gives way when a post is too long, in this order: the summary, the conditions, the funding,
then the headline. The deadline, the status, the source, its link and the closing sentence never do.
With a checked Persian text the headline, summary, funding and conditions are Persian; without one
they are the source's own words, in quotation marks. Everything else is written by the bot.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from wanger_study.core.telegram_html import esc, link, utf16_len
from wanger_study.core.text import to_persian_digits
from wanger_study.domain.deadlines import Deadline, DeadlineSet
from wanger_study.domain.enums import DeadlineStatus
from wanger_study.domain.facts import Facts
from wanger_study.domain.jalali import GREGORIAN_MONTHS_FA, MONTHS_FA, to_jalali
from wanger_study.domain.sentences import sentences

MAX_HASHTAGS = 3
MAX_DEADLINES = 4
MAX_SUMMARY_SENTENCES = 3
MAX_SUMMARY_CHARS = 700
#: fixed texts, never written or translated by an AI
CLOSING = "ℹ️ پیش از اقدام، شرایط را در سایت رسمی بررسی کنید."
NOT_STATED = "در منبع ذکر نشده"
SEE_SOURCE = "در منبع آمده است؛ لینک را ببینید"
STATUS_OFFICIAL = "رسمی"
STATUS_CONFIRMED = "تأییدشده"  # an unofficial report confirmed by an official source
STATUS_EARLY = "گزارش اولیه"
DEFAULT_ICON = "📰"
#: first line of a post that answers an earlier one
NOTE_CONFIRMED = "☑️ تأیید رسمی گزارش اولیهٔ بالا"
NOTE_UPDATE = "🔁 خبر تازه دربارهٔ همین فرصت"
OVER = "مهلت گذشته است"


@dataclass(frozen=True, slots=True)
class PostContent:
    icon: str
    title: str
    countries: Sequence[str]  # shown names, with flags
    levels: Sequence[str]
    summary: str  # "" when the licence does not allow quoting it
    opportunity: bool
    facts: Facts
    deadlines: DeadlineSet
    status: str
    source_name: str
    url: str
    hashtags: Sequence[str] = field(default_factory=list)
    quoted: bool = True  # the source's own words; False: a Persian text
    note: str = ""


@dataclass(frozen=True, slots=True)
class CorrectionContent:
    title: str
    before: DeadlineSet  # what the earlier post said
    now: DeadlineSet
    status: str
    source_name: str
    url: str


def hashtag(tag: str) -> str:
    """``هزینه تحصیل`` → ``#هزینه_تحصیل`` (a hashtag cannot hold spaces or ``#``)."""
    clean = "_".join(tag.replace("#", " ").split())
    return f"#{esc(clean)}" if clean else ""


def short_summary(text: str) -> str:
    """One to three whole sentences of the source's own summary."""
    out: list[str] = []
    for sentence in sentences(text)[:MAX_SUMMARY_SENTENCES]:
        if len(" ".join([*out, sentence])) > MAX_SUMMARY_CHARS:
            break
        out.append(sentence)
    return " ".join(out)


def deadline_line(item: Deadline, now: datetime, *, days_left: bool = True) -> str:
    """``۱۷ ژانویهٔ ۲۰۲۷ (۲۷ دی ۱۴۰۵) — ۲۴ روز مانده``: only what the source states."""
    if item.status is DeadlineStatus.ROLLING:
        return "پذیرش مستمر (بدون ددلاین ثابت)"
    day = item.date
    if day is None:  # published by the owner's decision only: the source's words, as they are
        return f"«{esc(item.raw)}» (تاریخ کامل {NOT_STATED})"
    year, month, dom = to_jalali(day)
    text = (
        f"{day.day} {GREGORIAN_MONTHS_FA[day.month - 1]} {day.year} "
        f"({dom} {MONTHS_FA[month - 1]} {year})"
    )
    left = item.days_left(now) if days_left else None
    if left is not None and left >= 0:
        text += f" — {left} روز مانده" if left else " — امروز آخرین روز است"
    text = to_persian_digits(text)
    if item.at_time is not None:
        clock = f"ساعت {to_persian_digits(item.at_time.strftime('%H:%M'))}"
    elif item.time_text:
        clock = f"ساعت: {esc(item.time_text)}"
    else:
        clock = f"ساعت: {NOT_STATED}"
    if item.tz_text:
        clock += f" به وقت {esc(item.tz_text)}"
    elif item.time_text:
        clock += f" (منطقهٔ زمانی {NOT_STATED})"
    if item.label:
        text += f" [{esc(item.label)}]"
    return f"{text}؛ {clock}"


def _deadline_block(deadlines: DeadlineSet, now: datetime) -> list[str]:
    shown = [d for d in deadlines.exact if not d.surely_over(now)][:MAX_DEADLINES]
    shown += deadlines.unclear[: MAX_DEADLINES - len(shown)]
    lines = [deadline_line(d, now) for d in shown]
    if deadlines.rolling:
        lines.append(
            deadline_line(
                next(d for d in deadlines.items if d.status is DeadlineStatus.ROLLING), now
            )
        )
    if not lines:
        return [f"⏰ ددلاین: {NOT_STATED}"]
    if len(lines) == 1:
        return [f"⏰ ددلاین: {lines[0]}"]
    return ["⏰ ددلاین‌ها:", *(f"• {line}" for line in lines)]


def _facts(values: Sequence[str], long: bool, quoted: bool) -> str:
    if values:
        return " / ".join(f"«{esc(v)}»" if quoted else esc(v.rstrip(".")) for v in values)
    return SEE_SOURCE if long else NOT_STATED


def _build(post: PostContent, now: datetime) -> str:
    where = "، ".join(post.countries) or NOT_STATED
    level = "، ".join(post.levels) or NOT_STATED
    head = [post.note, ""] if post.note else []
    head += [
        f"{post.icon or DEFAULT_ICON} <b>{esc(post.title)}</b>",
        "",
        f"🌍 کشور: {esc(where)} | مقطع: {esc(level)}",
    ]
    if post.summary:
        head.append(f"📝 {esc(post.summary)}")
    facts: list[str] = []
    if post.opportunity:
        money = _facts(post.facts.funding, post.facts.funding_long, post.quoted)
        rules = _facts(post.facts.conditions, post.facts.conditions_long, post.quoted)
        facts += [
            f"💰 پوشش مالی: {money}",
            f"✅ شرایط اصلی: {rules}",
        ]
    if post.opportunity or post.deadlines.items:
        facts += _deadline_block(post.deadlines, now)
    tail = [f"📌 وضعیت: {post.status}", f"🔗 منبع: {link(post.url, post.source_name)}"]
    tags = " ".join(t for t in (hashtag(h) for h in list(post.hashtags)[:MAX_HASHTAGS]) if t)
    if tags:
        tail.append(tags)
    return "\n".join([*head, *facts, *tail]) + f"\n\n{CLOSING}"


def render_post(post: PostContent, now: datetime, limit: int = 4096) -> str:
    text = _build(post, now)
    if utf16_len(text) > limit and post.summary:
        post = replace(post, summary="")
        text = _build(post, now)
    if utf16_len(text) > limit and post.facts.conditions:
        post = replace(post, facts=replace(post.facts, conditions=[], conditions_long=True))
        text = _build(post, now)
    if utf16_len(text) > limit and post.facts.funding:
        post = replace(post, facts=replace(post.facts, funding=[], funding_long=True))
        text = _build(post, now)
    title = post.title
    while utf16_len(text) > limit and len(title) > 1:
        over = utf16_len(text) - limit
        title = title[: max(1, len(title) - max(1, over // 5) - 1)].rstrip()
        text = _build(replace(post, title=title + "…"), now)
    return text


def _said(deadlines: DeadlineSet, now: datetime, *, current: bool) -> str:
    lines = []
    for item in deadlines.items[:MAX_DEADLINES]:
        line = deadline_line(item, now, days_left=current)
        if current and item.surely_over(now):
            line += f" — {OVER}"
        lines.append(line)
    return "\n   ".join(lines) or NOT_STATED


def render_correction(post: CorrectionContent, now: datetime, limit: int = 4096) -> str:
    """Written by the bot alone: the date readers saw, and the one the source states now."""

    def build(title: str) -> str:
        return (
            f"🔄 <b>اصلاح ددلاین</b>\n{esc(title)}\n\n"
            f"❌ پیش‌تر: {_said(post.before, now, current=False)}\n"
            f"✅ اکنون: {_said(post.now, now, current=True)}\n"
            f"📌 وضعیت: {post.status}\n🔗 منبع: {link(post.url, post.source_name)}\n\n{CLOSING}"
        )

    title = post.title
    text = build(title)
    while utf16_len(text) > limit and len(title) > 1:
        title = title[: len(title) // 2].rstrip()
        text = build(title + "…")
    return text
