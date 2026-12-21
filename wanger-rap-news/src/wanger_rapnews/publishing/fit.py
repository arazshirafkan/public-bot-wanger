"""Telegram length limits (spec §4): text 4096, caption 1024, counted after entity parsing.

Lengths here are the VISIBLE text (tags removed, entities unescaped) in UTF-16 code units, so a
caption can use all 1024 characters. The attribution + CTA block is never cut: when the text
does not fit, ``separate_text`` puts the attribution on the media and sends the full text after
it, ``truncate`` shortens only the news text (and needs the link to the original post).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from wanger_rapnews.core.telegram_html import split_html, utf16_len
from wanger_rapnews.enums import CaptionOverflow

SEPARATOR = "\n\n"
ELLIPSIS = "…"
#: a truncated caption keeps at least this many characters of news text, else separate_text
MIN_TRUNCATED_CHARS = 40
_TAG = re.compile(r"<[^>]*>")
_ATOM = re.compile(r"<[^>]+>|&#?\w+;|[^<&]+|[<&]")
_OPEN = re.compile(r"^<([a-zA-Z][a-zA-Z0-9-]*)[^>]*>$")
_CLOSE = re.compile(r"^</([a-zA-Z][a-zA-Z0-9-]*)\s*>$")


def visible_text(markup: str) -> str:
    return html.unescape(_TAG.sub("", markup))


def visible_len(markup: str) -> int:
    return utf16_len(visible_text(markup))


def compose(*parts: str | None) -> str:
    return SEPARATOR.join(p.strip() for p in parts if p and p.strip())


def truncate_html(markup: str, limit: int) -> str:
    """At most ``limit`` visible characters (ellipsis included), tags kept balanced."""
    if visible_len(markup) <= limit:
        return markup
    budget = limit - utf16_len(ELLIPSIS)
    out: list[str] = []
    open_tags: list[str] = []
    used = 0
    for atom in _ATOM.findall(markup):
        if atom.startswith("<"):
            closing = _CLOSE.match(atom)
            if closing:
                name = closing.group(1).lower()
                if name in open_tags:
                    while open_tags:
                        top = open_tags.pop()
                        out.append(f"</{top}>")
                        if top == name:
                            break
                continue
            opening = _OPEN.match(atom)
            if opening and not atom.endswith("/>"):
                open_tags.append(opening.group(1).lower())
            out.append(atom)
            continue
        text = html.unescape(atom) if atom.startswith("&") else atom
        size = utf16_len(text)
        if used + size <= budget:
            out.append(atom)
            used += size
            continue
        room = budget - used
        piece = ""
        for ch in text:
            if utf16_len(piece + ch) > room:
                break
            piece += ch
        space = piece.rfind(" ")
        if space > len(piece) // 2:
            piece = piece[:space]
        out.append(html.escape(piece.rstrip(" ,.;:-–—،؛"), quote=False))
        break
    out.append(ELLIPSIS)
    while open_tags:
        out.append(f"</{open_tags.pop()}>")
    return "".join(out)


def fit_text(body: str, footer: str, *, limit: int) -> list[str]:
    """Text messages: body + attribution, split when needed; the attribution stays whole in
    the last message."""
    full = compose(body, footer)
    if visible_len(full) <= limit:
        return [full]
    # split_html measures the HTML source (never shorter than the visible text): safe
    room = max(200, limit - utf16_len(footer) - utf16_len(SEPARATOR))
    chunks = split_html(body.strip(), room)
    if not chunks:
        return [footer]
    chunks[-1] = compose(chunks[-1], footer)
    return chunks


@dataclass(frozen=True, slots=True)
class CaptionFit:
    caption: str
    #: text messages sent after the media (the first one as a reply to it)
    follow_up: list[str] = field(default_factory=list)
    layout: str = "full"  # full | truncated | separate_text


def fit_caption(
    body: str,
    footer: str,
    *,
    caption_limit: int,
    text_limit: int,
    overflow: CaptionOverflow,
    can_truncate: bool,
    head: str | None = None,
) -> CaptionFit:
    full = compose(body, footer)
    if visible_len(full) <= caption_limit:
        return CaptionFit(caption=full)
    if overflow is CaptionOverflow.TRUNCATE and can_truncate:
        room = caption_limit - visible_len(footer) - utf16_len(SEPARATOR)
        if room >= MIN_TRUNCATED_CHARS:
            return CaptionFit(
                caption=compose(truncate_html(body, room), footer), layout="truncated"
            )
    short = compose(head, footer)
    if visible_len(short) > caption_limit:
        short = footer
    return CaptionFit(
        caption=short, follow_up=fit_text(body, footer, limit=text_limit), layout="separate_text"
    )
