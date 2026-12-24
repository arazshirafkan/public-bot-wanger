"""«🗞 خلاصهٔ امروز بازارها» and «📆 مرور هفته»: headlines of sent posts.
Fixed wording, no AI."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from zoneinfo import ZoneInfo

from wanger_trade.domain.calendar import WEEKDAYS_FA, date_fa
from wanger_trade.domain.digest import DigestItem
from wanger_trade.domain.text import to_persian_digits, truncate
from wanger_trade.formatting.post import CONTRADICTION_TITLE, DISCLAIMER
from wanger_trade.formatting.telegram_html import esc, link, utf16_len

NOTE = "🕒 ساعتِ هر خبر به وقت تهران است؛ عدد و قیمتِ هر سطر مربوط به همان ساعت است."
MAX_TITLE = 120


def _line(mark: str, item: DigestItem, tz: ZoneInfo, *, weekday: bool) -> str:
    local = item.at.astimezone(tz)
    when = to_persian_digits(local.strftime("%H:%M"))
    if weekday:
        when = f"{WEEKDAYS_FA[local.weekday()]} {when}"
    status = CONTRADICTION_TITLE if item.disputed else item.status
    return f"{mark} {when} · {link(item.url, truncate(item.title, MAX_TITLE))} ({esc(status)})"


def _page(title: str, blocks: Sequence[str], tag: str) -> str:
    return "\n\n".join([title, *blocks, NOTE, f"#{tag}", DISCLAIMER])


def render_daily(
    day: date,
    sections: Sequence[tuple[str, str, Sequence[DigestItem]]],  # icon, market name, items
    tz: ZoneInfo,
    limit: int = 4096,
) -> str:
    title = f"🗞 <b>خلاصهٔ امروز بازارها</b>\n{to_persian_digits(date_fa(day))}"
    blocks = [
        "\n".join(
            [f"{icon} <b>{esc(name)}</b>", *(_line("•", i, tz, weekday=False) for i in items)]
        )
        for icon, name, items in sections
    ]
    text = _page(title, blocks, "خلاصه_روز")
    while utf16_len(text) > limit and len(blocks) > 1:  # the least important market goes first
        blocks.pop()
        text = _page(title, blocks, "خلاصه_روز")
    return text


def render_weekly(day: date, items: Sequence[DigestItem], tz: ZoneInfo, limit: int = 4096) -> str:
    title = f"📆 <b>مرور هفتهٔ بازارها</b>\nهفتهٔ منتهی به {to_persian_digits(date_fa(day))}"
    lines = [
        _line(f"{to_persian_digits(str(n))}.", item, tz, weekday=True)
        for n, item in enumerate(items, 1)
    ]
    text = _page(title, ["\n".join(lines)], "مرور_هفته")
    while utf16_len(text) > limit and len(lines) > 1:
        lines.pop()
        text = _page(title, ["\n".join(lines)], "مرور_هفته")
    return text
