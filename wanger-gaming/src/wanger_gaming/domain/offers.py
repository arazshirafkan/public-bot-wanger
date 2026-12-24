"""Free games and the release calendar: the items of the two APIs. Pure data and wording."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from wanger_gaming.domain.languages import PartialDate


@dataclass(frozen=True, slots=True)
class Offer:
    """A game that can be claimed for free, for a limited time."""

    external_id: str
    game: str
    store: str
    devices: tuple[str, ...]  # besides the PC
    worth: str  # "$6.99"; "" = unknown
    starts_at: datetime
    ends_at: datetime
    url: str
    note: str = ""  # the site's own short description

    @property
    def title(self) -> str:
        return f"{self.game} is free to claim on {self.store}"

    @property
    def text(self) -> str:
        """Everything the bot may say about it: the AI summarizes this and nothing else."""
        end = f"{self.ends_at:%B} {self.ends_at.day}, {self.ends_at.year}"
        parts = [f"{self.game} is free to claim on {self.store} until {end}."]
        if self.devices:
            parts.append(f"It is offered for {' and '.join(self.devices)}.")
        if self.worth:
            parts.append(f"Its regular price is {self.worth}.")
        return " ".join([*parts, self.note]).strip()


_GIVEAWAY = re.compile(r"^(?P<game>.+?)\s*\((?P<store>[^()]+)\)\s*Giveaway$", re.IGNORECASE)


def giveaway_game(title: str) -> str | None:
    """``Fortune Seller (Epic Games) Giveaway`` → the game. None: a key, DLC or other wording."""
    match = _GIVEAWAY.match(title.strip())
    return match.group("game") if match else None


@dataclass(frozen=True, slots=True)
class CalendarEntry:
    """One game's date on some platforms, as the calendar source states it."""

    game: str
    platforms: tuple[str, ...]
    date: PartialDate
    hypes: int
    url: str


def merge_platforms(entries: list[CalendarEntry]) -> list[CalendarEntry]:
    """The same game and date on several platforms = one entry."""
    out: dict[tuple[str, PartialDate], CalendarEntry] = {}
    for e in entries:
        known = out.get((e.game, e.date))
        platforms = tuple(dict.fromkeys([*(known.platforms if known else ()), *e.platforms]))
        out[(e.game, e.date)] = CalendarEntry(e.game, platforms, e.date, e.hypes, e.url)
    return list(out.values())
