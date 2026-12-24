"""A quote and its rules: unit, source and time always travel with the number, and an old price is
no price. Pure."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    price: Decimal
    unit: str  # USD
    change_24h: Decimal | None  # percent
    at: datetime  # the provider's own time of this price
    source: str
    url: str

    def current(self, now: datetime, max_age: timedelta) -> bool:
        return -timedelta(minutes=2) <= now - self.at <= max_age


@dataclass(frozen=True, slots=True)
class ReferenceRate:
    """An official daily fixing: never shown as the current price."""

    pair: str  # EUR/USD
    rate: Decimal
    day: date
    source: str
    url: str


def shown_price(price: Decimal) -> str:
    """1,234.56 above one, four significant digits below it."""
    if price >= 1:
        return f"{price:,.2f}"
    digits = -price.adjusted() + 3
    return f"{price:.{min(digits, 12)}f}"
