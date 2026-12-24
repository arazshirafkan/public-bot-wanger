"""Price lines: number, unit, change, time and source always together. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from zoneinfo import ZoneInfo

from wanger_trade.domain.calendar import date_fa
from wanger_trade.domain.market_data import Quote, ReferenceRate, shown_price
from wanger_trade.domain.text import to_persian_digits
from wanger_trade.formatting.post import local_time
from wanger_trade.formatting.telegram_html import esc, link

_UNITS_FA = {"USD": "دلار"}


def number_fa(text: str) -> str:
    return to_persian_digits(text.replace(",", "٬").replace(".", "٫"))


def price_line(quote: Quote, tz: ZoneInfo) -> str:
    """«💵 قیمت BTC: ۹۷٬۴۳۱٫۲۲ دلار (۲۴ ساعت: ۲٫۱٪ کاهش) · ساعت ۱۴:۳۰ تهران»"""
    change = ""
    if quote.change_24h is not None:
        size = f"{abs(quote.change_24h):.1f}"
        if size == "0.0":
            word = "بدون تغییر"
        else:
            word = f"{number_fa(size)}٪ {'افزایش' if quote.change_24h > 0 else 'کاهش'}"
        change = f" (۲۴ ساعت: {word})"
    unit = _UNITS_FA.get(quote.unit, quote.unit)
    return (
        f"💵 قیمت {esc(quote.symbol)}: {number_fa(shown_price(quote.price))} {esc(unit)}{change}"
        f" · ساعت {local_time(quote.at, tz)}"
    )


def price_lines(quotes: Sequence[Quote], tz: ZoneInfo) -> list[str]:
    if not quotes:
        return []
    sources = dict.fromkeys((q.url, q.source) for q in quotes)
    return [*(price_line(q, tz) for q in quotes), *(link(u, name) for u, name in sources)]


def reference_line(rate: ReferenceRate) -> str:
    return (
        f"💶 نرخ مرجع {esc(rate.pair)}: {number_fa(str(rate.rate))}"
        f" — {to_persian_digits(date_fa(rate.day))} · منبع: {link(rate.url, rate.source)}\n"
        "(نرخ رسمی روزانه برای اطلاع؛ قیمت لحظه‌ای بازار نیست.)"
    )
