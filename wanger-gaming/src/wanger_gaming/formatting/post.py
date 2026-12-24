"""The channel posts. ``render_language_post``: a checked text with the labels, hashtags, platform
names and date format of its channel's language. ``render_post``: the Phase 1 post (the source's
own title, Persian labels), used on the test channel only while there is no AI key.

Every dynamic value is escaped here; the link is an ``<a>`` only for http(s) URLs. The source line
and the link are never dropped: only the summary and the title are shortened.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.enums import EventType
from wanger_gaming.domain.languages import LanguageRules, PartialDate
from wanger_gaming.domain.releases import date_of
from wanger_gaming.domain.text import truncate
from wanger_gaming.domain.urls import domain_of
from wanger_gaming.formatting.telegram_html import esc, link, utf16_len

MAX_HASHTAGS = 3
MAX_PLATFORMS = 6
DEFAULT_ICON = "🎮"
BREAKING_ICON = "🚨"
ICONS: dict[EventType, str] = {
    EventType.RELEASE_DATE: "📅",
    EventType.DELAY: "⏳",
    EventType.UPDATE_PATCH: "🔧",
    EventType.FREE_GAME: "🎁",
    EventType.STUDIO_BUSINESS: "🏢",
    EventType.ACQUISITION: "🏢",
    EventType.LAYOFFS: "🏢",
    EventType.RUMOR_LEAK: "🕵️",
}


def hashtag(tag: str) -> str:
    """``Red Dead`` → ``#Red_Dead`` (a hashtag cannot hold spaces or ``#``)."""
    clean = "_".join(tag.replace("#", " ").split())
    return f"#{esc(clean)}" if clean else ""


def status_label(event_type: EventType, official: bool) -> str:
    if event_type is EventType.RUMOR_LEAK:  # even from an official source: never upgraded
        return "شایعه"
    return "رسمی" if official else "گزارش"


def render_post(
    *,
    title: str,
    source_name: str,
    url: str,
    event_type: EventType = EventType.OTHER,
    official: bool = False,
    platforms: Sequence[str] = (),
    hashtags: Sequence[str] = (),
    limit: int = 4096,
) -> str:
    icon = ICONS.get(event_type, DEFAULT_ICON)
    tail = [""]
    if platforms:
        tail.append(f"🕹 پلتفرم: {esc(', '.join(list(platforms)[:MAX_PLATFORMS]))}")
    tail += [
        f"📌 وضعیت: {status_label(event_type, official)}",
        f"📰 منبع: {esc(source_name)}",
        f"🔗 {link(url, domain_of(url) or url)}",
    ]
    tags = " ".join(t for t in (hashtag(h) for h in list(hashtags)[:MAX_HASHTAGS]) if t)
    if tags:
        tail += ["", tags]
    rest = "\n".join(tail)

    def text(shown: str) -> str:
        return f"{icon} <b>{esc(shown)}</b>\n{rest}"

    size = len(title)
    while utf16_len(text(title)) > limit and size > 1:
        size = size * 3 // 4
        title = truncate(title, size)
    return text(title)


def language_tag(rules: LanguageRules) -> str:
    """First line on the test channel, where every language arrives."""
    return f"🌐 {esc(rules.cfg.native)} ({esc(rules.code)})"


def icon_of(event_type: EventType, *, rumor: bool = False, breaking: bool = False) -> str:
    if rumor:  # a rumour is never shown as breaking news
        return ICONS[EventType.RUMOR_LEAK]
    return BREAKING_ICON if breaking else ICONS.get(event_type, DEFAULT_ICON)


@dataclass(frozen=True, slots=True)
class DigestLine:
    icon: str
    title: str
    url: str


def render_digest(
    *,
    rules: LanguageRules,
    kind: str,  # daily | weekly
    when: str,
    lines: Sequence[DigestLine],
    trending: Sequence[str] = (),
    tag: bool = False,
    limit: int = 4096,
) -> str:
    """The titles of posts that are out, each with a link to its post."""
    labels = rules.cfg.labels
    head = f"{language_tag(rules)}\n" if tag else ""
    head += f"🗞 <b>{esc(labels[kind])}</b> · {esc(when)}\n"
    names = esc(" · ".join(trending))
    tail = f"\n\n🔥 {esc(labels['trending'])}: {names}" if trending else ""
    shown = [f"{line.icon} {link(line.url, line.title)}" for line in lines]
    while len(shown) > 1 and utf16_len(head + "\n\n".join(["", *shown]) + tail) > limit:
        shown.pop()  # the least important one
    return head + "\n" + "\n\n".join(shown) + tail


def difference_value(rules: LanguageRules, kind: str, side: Mapping[str, Any]) -> str:
    """What one source states, in this language."""
    if kind == "release":
        date = date_of(side.get("value"))
        return rules.format_date(date) if date else ""
    if kind == "denial":
        return rules.cfg.labels["denies" if side.get("denies") else "rumor"]
    value = side.get("value") or {}
    return rules.format_number(round(float(value["value"]))) + str(value.get("currency") or "")


def difference_line(rules: LanguageRules, found: Sequence[Mapping[str, Any]]) -> str:
    """``⚠️ Reports differ: IGN: March 2027 · VGC: April 2027``. Every side, no verdict."""
    sides: list[str] = []
    for d in found:
        for side in (d["a"], d["b"]):
            value = difference_value(rules, str(d["kind"]), side)
            text = f"{side['source']}: {value}"
            if value and text not in sides:
                sides.append(text)
    if len(sides) < 2:
        return ""
    return f"⚠️ {esc(rules.cfg.labels['differs'])}: {esc(' · '.join(sides[:4]))}"


def render_language_post(
    *,
    rules: LanguageRules,
    title: str,
    summary: str,
    certainty: Certainty,
    event_type: EventType,
    source_name: str,
    url: str,
    platforms: Sequence[str] = (),
    release: PartialDate | None = None,
    hashtags: Sequence[str] = (),
    tag: bool = False,
    breaking: bool = False,
    more_sources: Sequence[tuple[str, str]] = (),
    differs: Sequence[Mapping[str, Any]] = (),
    limit: int = 4096,
) -> str:
    cfg, labels = rules.cfg, rules.cfg.labels
    icon = icon_of(event_type, rumor=certainty is Certainty.RUMOR, breaking=breaking)
    head = f"{language_tag(rules)}\n" if tag else ""
    tail = []
    if platforms:
        names = [cfg.platform_names.get(p, p) for p in list(platforms)[:MAX_PLATFORMS]]
        tail.append(f"🕹 {esc(labels['platform'])}: {esc(', '.join(names))}")
    if release is not None and (when := rules.format_date(release)):
        tail.append(f"📅 {esc(labels['release'])}: {esc(when)}")
    tail.append(f"📌 {esc(labels['status'])}: {esc(labels[certainty.value])}")
    if line := difference_line(rules, differs):
        tail.append(line)
    sources = " · ".join(link(u, name) for name, u in [(source_name, url), *more_sources])
    tail.append(f"🔗 {esc(labels['source'])}: {sources}")
    names = [cfg.hashtags.get(h, h) for h in list(hashtags)[:MAX_HASHTAGS]]
    if tags := " ".join(t for t in map(hashtag, names) if t):
        tail.append(tags)
    rest = "\n".join(tail)

    def text(shown_title: str, shown_summary: str) -> str:
        return f"{head}{icon} <b>{esc(shown_title)}</b>\n\n{esc(shown_summary)}\n\n{rest}"

    while utf16_len(text(title, summary)) > limit and max(len(title), len(summary)) > 1:
        if len(summary) >= len(title):
            summary = truncate(summary, max(1, len(summary) * 3 // 4))
        else:
            title = truncate(title, max(1, len(title) * 3 // 4))
    return text(title, summary)
