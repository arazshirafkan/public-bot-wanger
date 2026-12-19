"""Posts of the editions in other languages (Phase 7): title, summary, source + link.

Same rules as the Persian post: every dynamic value escaped, the source always named and linked,
never longer than ``limit`` (UTF-16; the summary gives way first). Arabic is right-to-left like
Persian; Telegram renders the direction itself.
"""

from __future__ import annotations

from wanger_sports.formatting.telegram_html import esc, link, utf16_len

LABELS = {
    "en": {"source": "Source", "breaking": "BREAKING"},
    "ar": {"source": "المصدر", "breaking": "عاجل"},
    "tr": {"source": "Kaynak", "breaking": "SON DAKİKA"},
    "fa": {"source": "منبع", "breaking": "فوری"},
}


def render_localized_post(
    *,
    language: str,
    title: str,
    summary: str,
    source_name: str,
    url: str,
    breaking: bool = False,
    limit: int = 4096,
) -> str:
    labels = LABELS.get(language, LABELS["en"])
    head = f"🚨 <b>{esc(labels['breaking'])}</b>\n" if breaking else ""
    tail = f"🔗 {esc(labels['source'])}: {link(url, source_name)}"

    def build(body: str) -> str:
        return f"{head}<b>{esc(title)}</b>\n\n{esc(body)}\n\n{tail}"

    text = build(summary)
    body = summary
    while utf16_len(text) > limit and body:
        body = body[: max(0, len(body) - 200)].rstrip() + "…" if len(body) > 200 else ""
        text = build(body)
    return text
