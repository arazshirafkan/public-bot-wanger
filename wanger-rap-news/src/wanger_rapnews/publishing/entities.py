"""Source formatting (Bot API entities, UTF-16 offsets) → Telegram HTML. Pure.

Bold, italic, underline, strikethrough, spoiler, code, pre, links, user mentions and
blockquotes are kept; custom emoji become their plain fallback emoji (a bot cannot send custom
emoji without a Fragment username); auto-detected kinds (url, @mention, #hashtag …) need no tag.
Overlapping entities are closed and reopened so the HTML always nests.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.core.telegram_html import esc, safe_href

_SIMPLE = {
    "bold": "b",
    "italic": "i",
    "underline": "u",
    "strikethrough": "s",
    "spoiler": "tg-spoiler",
    "code": "code",
    "blockquote": "blockquote",
}
_NO_NESTING = {"code", "pre"}


@dataclass(frozen=True, slots=True)
class _Entity:
    start: int
    end: int
    kind: str
    open_tag: str
    close_tag: str


def _tags(entity: Mapping[str, Any]) -> tuple[str, str] | None:
    kind = str(entity.get("type", ""))
    if kind in _SIMPLE:
        tag = _SIMPLE[kind]
        return f"<{tag}>", f"</{tag}>"
    if kind == "expandable_blockquote":
        return "<blockquote expandable>", "</blockquote>"
    if kind == "pre":
        language = str(entity.get("language") or "")
        if language and language.replace("-", "").replace("+", "").isalnum():
            return f'<pre><code class="language-{html.escape(language)}">', "</code></pre>"
        return "<pre>", "</pre>"
    if kind == "text_link":
        href = safe_href(str(entity.get("url") or ""))
        if href is None:
            return None
        return f'<a href="{html.escape(href, quote=True)}">', "</a>"
    if kind == "text_mention":
        user = entity.get("user") or {}
        user_id = user.get("id") if isinstance(user, Mapping) else None
        if isinstance(user_id, int):
            return f'<a href="tg://user?id={user_id}">', "</a>"
    return None


def entities_to_html(text: str, entities: Sequence[Mapping[str, Any]]) -> str:
    units = text.encode("utf-16-le")
    size = len(units) // 2
    items: list[_Entity] = []
    for raw in entities:
        tags = _tags(raw)
        if tags is None:
            continue
        start = int(raw.get("offset", -1))
        end = start + int(raw.get("length", 0))
        if start < 0 or end <= start or end > size:
            continue
        items.append(_Entity(start, end, str(raw.get("type")), tags[0], tags[1]))
    items.sort(key=lambda e: (e.start, -e.end))
    # inside code / pre Telegram allows no other entity
    kept: list[_Entity] = []
    for item in items:
        if any(o.kind in _NO_NESTING and o.start <= item.start < o.end for o in kept):
            continue
        kept.append(item)
    bounds = sorted({0, size, *(e.start for e in kept), *(e.end for e in kept)})
    out: list[str] = []
    stack: list[_Entity] = []
    opening = {b: [e for e in kept if e.start == b] for b in bounds}
    previous = 0
    for bound in bounds:
        if bound > previous:
            out.append(esc(units[previous * 2 : bound * 2].decode("utf-16-le", errors="ignore")))
            previous = bound
        closing = {id(e) for e in stack if e.end == bound}
        if closing:
            reopen: list[_Entity] = []
            while closing:
                top = stack.pop()
                out.append(top.close_tag)
                if id(top) in closing:
                    closing.discard(id(top))
                else:
                    reopen.append(top)
            for item in reversed(reopen):
                out.append(item.open_tag)
                stack.append(item)
        for item in opening.get(bound, []):
            out.append(item.open_tag)
            stack.append(item)
    while stack:
        out.append(stack.pop().close_tag)
    return "".join(out)
