"""Funding and conditions, quoted from the source. Pure.

Without a checked Persian text nothing is rephrased: the source's own whole sentence is quoted, so
a "not" or an "except" can never get lost. A sentence that is too long is not cut; the post says so instead.
Whether Iranians or Afghans may apply is therefore shown only when a sentence of the source names
them, in the source's words.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_study.config.models import FactsFile, words
from wanger_study.core.keywords import KeywordMatcher
from wanger_study.core.text import normalize_for_match
from wanger_study.domain.sentences import sentences


@dataclass(frozen=True, slots=True)
class Facts:
    funding: list[str] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)
    #: the source says more about it, in a sentence too long to quote
    funding_long: bool = False
    conditions_long: bool = False


class FactReader:
    def __init__(self, cfg: FactsFile) -> None:
        self._cfg = cfg
        self._funding = KeywordMatcher(words(cfg.funding))
        self._conditions = KeywordMatcher(words(cfg.conditions))
        self._priority = KeywordMatcher(words(cfg.priority_conditions))

    def read(self, title: str, body: str) -> Facts:
        own = [s for s in sentences(body) if s != title]
        funding = self._having(self._funding, own) or self._having(self._funding, [title])
        conditions = self._having(self._conditions, own)
        first = self._having(self._priority, conditions)
        conditions = [*first, *(s for s in conditions if s not in first)]
        money, money_long = self._quotable(funding, 1)
        rules, rules_long = self._quotable(conditions, self._cfg.max_conditions)
        return Facts(money, rules, money_long, rules_long)

    @staticmethod
    def _having(matcher: KeywordMatcher, texts: Sequence[str]) -> list[str]:
        return [t for t in texts if matcher.find(normalize_for_match(t))]

    def _quotable(self, found: Sequence[str], limit: int) -> tuple[list[str], bool]:
        short = [s for s in found if len(s) <= self._cfg.max_quote_chars]
        return short[:limit], len(short) < len(found)
