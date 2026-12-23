"""What the owner switched in the bot: kept in ``settings``, read again in every run. The config
files stay the base and are never rewritten."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

PAUSED_KEY = "admin.paused"
MARKETS_OFF_KEY = "admin.markets_off"


@dataclass(frozen=True, slots=True)
class AdminState:
    paused: bool = False
    markets_off: frozenset[str] = frozenset()

    @classmethod
    def of(cls, paused: object, markets_off: object) -> AdminState:
        off = markets_off if isinstance(markets_off, list) else []
        return cls(paused is True, frozenset(str(m) for m in off))

    def toggled(self, market: str) -> list[str]:
        return sorted(self.markets_off ^ {market})

    def market_off(self, market: str | None) -> bool:
        return market is not None and market in self.markets_off


def market_ids(known: Collection[str], state: AdminState) -> dict[str, bool]:
    """Every known market → is it on."""
    return {market: market not in state.markets_off for market in known}
