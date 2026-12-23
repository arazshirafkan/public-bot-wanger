"""Names of games, studios and platforms inside texts. Pure."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from wanger_gaming.config.models import GamingFile
from wanger_gaming.domain.keywords import KeywordMatcher
from wanger_gaming.domain.languages import fold, squeeze
from wanger_gaming.domain.text import normalize_for_match

_LONG = 6


def has_name(name: str, text: str, *, case: bool = False) -> bool:
    """Is the name in the text? Suffixes of other scripts may touch it («Nintendo的»)."""
    needle, hay = (name, text) if case else (fold(name), fold(text))
    if not needle.strip():
        return False
    pattern = r"\s+".join(re.escape(part) for part in needle.split())
    if re.search(rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])", hay):
        return True
    short = squeeze(name)
    return not case and len(short) >= _LONG and short in squeeze(text)


@dataclass(frozen=True, slots=True)
class LocalName:
    """An official local name (glossary), checked by a human."""

    name: str
    aliases: tuple[str, ...]
    language: str
    local: str

    @property
    def spellings(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


class PlatformNames:
    """The platforms and models of gaming.yaml, by their display names."""

    def __init__(self, gaming: GamingFile) -> None:
        self._known: list[tuple[str, KeywordMatcher]] = []
        for platform in gaming.platforms:
            for model in platform.models:
                self._known.append((model.name, KeywordMatcher([model.name, *model.keywords])))
            self._known.append(
                (
                    platform.name,
                    KeywordMatcher([platform.name, *platform.keywords.for_language("en")]),
                )
            )

    def find(self, text: str) -> list[str]:
        normalized = normalize_for_match(text)
        return [name for name, matcher in self._known if matcher.find(normalized)]

    def accepted(self, proposed: Sequence[str], source: str) -> tuple[list[str], list[str]]:
        """(display names the source really has, proposals it does not have)."""
        in_source = set(self.find(source))
        good: list[str] = []
        bad: list[str] = []
        for item in proposed:
            known = self.find(item)
            exact = next((k for k in known if squeeze(k) == squeeze(item)), None)
            names = [exact] if exact else known[:1]
            if names and names[0] in in_source:
                good += names
            elif has_name(item, source):
                good.append(names[0] if names else item)
            else:
                bad.append(item)
        return list(dict.fromkeys(good)), bad


def known_names(
    gaming: GamingFile, franchise_ids: Iterable[str], publisher_ids: Iterable[str]
) -> list[str]:
    """Official names of the item's series and publishers (config/gaming.yaml)."""
    series, publishers = set(franchise_ids), set(publisher_ids)
    return [f.name for f in gaming.franchises if f.id in series] + [
        p.name for p in gaming.publishers if p.id in publishers
    ]
