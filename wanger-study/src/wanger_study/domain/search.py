"""Search over the published calls by country, level and field of study. Pure, no AI: a user's text
is only compared with the words of config/*.yaml."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from wanger_study.config.models import INTERNATIONAL, AppConfig, TermConfig, words
from wanger_study.core.keywords import KeywordMatcher
from wanger_study.core.text import normalize_for_match

ANY = "-"


@dataclass(frozen=True, slots=True)
class Query:
    country: str = ANY
    level: str = ANY
    field: str = ANY

    @property
    def parts(self) -> tuple[str, str, str]:
        return self.country, self.level, self.field


def match(
    query: Query, countries: Collection[str], levels: Collection[str], fields: Collection[str]
) -> bool | None:
    """True: everything asked for is stated. False: it fits, but the source leaves something open.
    None: it is about something else."""
    stated = True
    for wanted, found in zip(query.parts, (countries, levels, fields), strict=True):
        if wanted == ANY or wanted in found:
            continue
        if found and INTERNATIONAL not in found:
            return None
        stated = False
    return stated


class QueryReader:
    def __init__(self, config: AppConfig) -> None:
        self._countries = [
            (c.id, KeywordMatcher([*words(c.names), c.name_en, c.name_fa, *c.codes]))
            for c in config.countries.active
        ]
        self._levels = _matchers(config.levels.levels)
        self._fields = _matchers(config.fields_of_study.fields)

    def read(self, text: str) -> Query | None:
        """None: the text names nothing we know."""
        plain = normalize_for_match(text)
        query = Query(
            _best(self._countries, plain), _best(self._levels, plain), _best(self._fields, plain)
        )
        return None if query == Query() else query


def _matchers(terms: Sequence[TermConfig]) -> list[tuple[str, KeywordMatcher]]:
    return [
        (t.id, KeywordMatcher([*words(t.keywords), *t.search, t.name_fa]))
        for t in terms
        if t.active
    ]


def _best(matchers: Sequence[tuple[str, KeywordMatcher]], text: str) -> str:
    """The longest hit: "کارشناسی ارشد" is not "کارشناسی"."""
    hits = [(len(hit), term) for term, matcher in matchers for hit in matcher.find(text)]
    return max(hits, key=lambda pair: pair[0])[1] if hits else ANY
