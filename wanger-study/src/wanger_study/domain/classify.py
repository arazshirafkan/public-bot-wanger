"""Rule-based classification (Phase 1, no AI): category, countries, levels, fields, hashtags.

Deterministic and explainable: every decision keeps the words that caused it. The country of an
institution counts for its own news; any other source must name the country itself.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_study.config.models import (
    INTERNATIONAL,
    AppConfig,
    CategoryConfig,
    CountryConfig,
    SourceConfig,
    TermConfig,
    words,
)
from wanger_study.core.keywords import KeywordMatcher
from wanger_study.core.text import normalize_for_match


@dataclass(frozen=True, slots=True)
class Texts:
    """One item in the forms the matchers need: raw (codes are case-sensitive) + normalized."""

    raw_title: str
    raw_body: str
    title: str
    body: str

    @classmethod
    def of(cls, title: str, body: str) -> Texts:
        return cls(title, body, normalize_for_match(title), normalize_for_match(body))


@dataclass(frozen=True, slots=True)
class Classification:
    category: str | None  # None: not study news
    countries: list[str]
    levels: list[str]
    fields: list[str]
    hashtags: list[str]
    signal: bool  # the headline announces something (categories.yaml → signals)
    matched: dict[str, list[str]] = field(default_factory=dict)

    def explain(self) -> dict[str, Any]:
        return {"signal": self.signal, "hashtags": self.hashtags, "matched": self.matched}


class CountryMatcher:
    def __init__(self, country: CountryConfig, origin_prefixes: Sequence[str]) -> None:
        self.country = country
        self._names = _pattern(words(country.names))
        self._codes = (
            re.compile(rf"(?<![\w$.])(?:{'|'.join(re.escape(c) for c in country.codes)})(?![\w$])")
            if country.codes
            else None
        )
        origins = "|".join(re.escape(normalize_for_match(p)) for p in origin_prefixes)
        self._origin = re.compile(rf"(?<!\w)(?:{origins})\s+(?:the\s+)?$", re.IGNORECASE)

    def find(self, raw: str, normalized: str) -> list[str]:
        """Mentions of the country as a destination ("students from Turkey" is an origin)."""
        hits = [
            m.group(0)
            for m in self._names.finditer(normalized)
            if not self._origin.search(normalized[: m.start()])
        ]
        if self._codes is not None:
            hits += [
                m.group(0)
                for m in self._codes.finditer(raw)
                if not self._origin.search(raw[: m.start()])
            ]
        return list(dict.fromkeys(hits))


def _pattern(keywords: Sequence[str]) -> re.Pattern[str]:
    parts = []
    for raw in sorted(keywords, key=len, reverse=True):
        body = re.escape(normalize_for_match(raw.rstrip("*"))).replace(r"\ ", r"\s+")
        parts.append(body + (r"\w*" if raw.endswith("*") else ""))
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)")


class StudyClassifier:
    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._cfg = config.pipeline.classification
        origins = words(config.countries.origin_prefixes)
        self._countries = [CountryMatcher(c, origins) for c in config.countries.active]
        self._levels = _terms(config.levels.levels)
        self._fields = _terms(config.fields_of_study.fields)
        self._categories = [
            (c, KeywordMatcher(words(c.keywords)), KeywordMatcher(words(c.signals)))
            for c in config.categories.categories
            if c.active
        ]

    def classify(self, texts: Texts, source: SourceConfig) -> Classification:
        matched: dict[str, list[str]] = {}
        category = self._category(texts, source, matched)
        countries = self._find_countries(texts, source, matched)
        levels = _find_terms(self._levels, texts, matched, "level")
        fields = _find_terms(self._fields, texts, matched, "field")[: self._cfg.max_fields]
        return Classification(
            category=category.id if category else None,
            countries=countries,
            levels=levels,
            fields=fields,
            hashtags=self._hashtags(category, countries),
            signal=self._signal(category, texts, matched),
            matched=matched,
        )

    def _category(
        self, texts: Texts, source: SourceConfig, matched: dict[str, list[str]]
    ) -> CategoryConfig | None:
        """The headline decides, then the text. A source's own purpose stands in for a headline
        that says nothing, or only something weaker ("Applications are open" on a scholarship
        site): the order of categories.yaml decides, so visa news is always visa news."""
        found = self._first_category(texts.title, matched)
        default = self._config.categories.get(source.default_category)
        if default is not None and default.active:
            order = [c.id for c in self._config.categories.categories]
            if found is None or order.index(default.id) < order.index(found.id):
                matched[f"category:{default.id}"] = ["source default"]
                return default
        return found or self._first_category(texts.body, matched)

    def _first_category(self, text: str, matched: dict[str, list[str]]) -> CategoryConfig | None:
        for category, matcher, _signals in self._categories:
            hits = matcher.find(text)
            if hits:
                matched[f"category:{category.id}"] = hits
                return category
        return None

    def _signal(
        self, category: CategoryConfig | None, texts: Texts, matched: dict[str, list[str]]
    ) -> bool:
        if category is None:
            return False
        for own, matcher, signals in self._categories:
            if own.id == category.id:
                if not signals:  # the headline itself must be about it ("cost of living" in the
                    # text of any story is not news about it); visa news is never dropped here
                    return own.owner_approval or bool(matcher.find(texts.title))
                hits = signals.find(texts.title)
                if hits:
                    matched["signal"] = hits
                return bool(hits)
        return False

    def _find_countries(
        self, texts: Texts, source: SourceConfig, matched: dict[str, list[str]]
    ) -> list[str]:
        if source.is_official and source.country is not None:
            matched[f"country:{source.country}"] = ["the institution's own country"]
            return [source.country]
        for raw, normalized in ((texts.raw_title, texts.title), (texts.raw_body, texts.body)):
            found: list[str] = []
            for matcher in self._countries:
                hits = matcher.find(raw, normalized)
                if hits:
                    matched[f"country:{matcher.country.id}"] = hits
                    found.append(matcher.country.id)
            if found:
                return found[: self._cfg.max_countries]
        return []

    def _hashtags(self, category: CategoryConfig | None, countries: Sequence[str]) -> list[str]:
        tags = [category.hashtag] if category else []
        for country_id in countries:
            country = self._config.countries.get(country_id)
            if country is not None and country_id != INTERNATIONAL:
                tags.append(country.hashtag)
        return list(dict.fromkeys(tags))[: self._cfg.max_hashtags]


def _terms(terms: Sequence[TermConfig]) -> list[tuple[str, KeywordMatcher]]:
    return [(t.id, KeywordMatcher(words(t.keywords))) for t in terms if t.active]


def _find_terms(
    terms: Sequence[tuple[str, KeywordMatcher]],
    texts: Texts,
    matched: dict[str, list[str]],
    kind: str,
) -> list[str]:
    """The headline's; those of the text only when the headline names none."""
    for place in (texts.title, texts.body):
        found: list[str] = []
        for term_id, matcher in terms:
            hits = matcher.find(place)
            if hits:
                matched[f"{kind}:{term_id}"] = hits
                found.append(term_id)
        if found:
            return found
    return []
