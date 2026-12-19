"""Persian names (spec C3): the glossary is read first, the AI only proposes new names.

A name is looked up by its original spelling or an alias (whole words, normalized). Entries come
from ``config/glossary.yaml`` (owner-edited) and from the ``name_glossary`` table (the AI's
proposals and the admins' confirmations); a verified spelling is mandatory for the AI.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from wanger_sports.domain.keywords import KeywordMatcher
from wanger_sports.domain.text import normalize_for_match


@dataclass(frozen=True, slots=True)
class Name:
    original: str
    fa: str
    kind: str
    verified: bool
    sport: str | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)

    def spellings(self) -> list[str]:
        return [self.original, *self.aliases]


class Glossary:
    def __init__(self, names: Iterable[Name]) -> None:
        # a verified entry wins over a proposal for the same spelling
        by_key: dict[str, Name] = {}
        for name in sorted(names, key=lambda n: n.verified):
            for spelling in name.spellings():
                key = normalize_for_match(spelling)
                if key:
                    by_key[key] = name
        self._by_key = by_key
        self._matcher = KeywordMatcher(list(by_key))

    def __len__(self) -> int:
        return len(self._by_key)

    def get(self, spelling: str) -> Name | None:
        return self._by_key.get(normalize_for_match(spelling))

    def find(self, text: str, limit: int = 20) -> list[Name]:
        """Names of the glossary that occur in ``text`` (distinct entries, in order)."""
        found: dict[str, Name] = {}
        for key in self._matcher.find(normalize_for_match(text)):
            name = self._by_key.get(key)
            if name is not None:
                found.setdefault(normalize_for_match(name.original), name)
            if len(found) >= limit:
                break
        return list(found.values())

    def verified_map(self, names: Sequence[Name]) -> dict[str, str]:
        """normalized spelling → verified Persian, for the guard (only the names given)."""
        out: dict[str, str] = {}
        for name in names:
            if name.verified:
                for spelling in name.spellings():
                    out[normalize_for_match(spelling)] = name.fa
        return out


def for_prompt(names: Sequence[Name]) -> list[dict[str, object]]:
    return [{"original": n.original, "fa": n.fa, "verified": n.verified} for n in names]
