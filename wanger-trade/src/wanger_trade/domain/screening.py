"""What may go out without a human (Phase 1, no AI). Pure and explainable.

Three outcomes, strictest first:
- **reject** — advertising, technical analysis, round-ups, small price moves, not market news;
- **hold** — sensitive (rumour, analyst's opinion, lawsuit, hack, bankruptcy, sanctions,
  accusations, or the wording of a trading signal): only a human may publish it. The review
  cards arrive in Phase 2; until then a held item simply never goes out;
- **pass**.

Reject beats hold, except that an official institution is never "advertising": a regulator's
text about an airdrop fraud is held for a human instead of being dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from wanger_trade.config.models import AppConfig, SourceConfig
from wanger_trade.domain.enums import OFFICIAL_FACTS, EventType
from wanger_trade.domain.keywords import KeywordMatcher
from wanger_trade.domain.markets import Classification, Texts
from wanger_trade.domain.text import normalize_for_match, normalize_numbers

_PERCENT = re.compile(r"(?<![\w.,])[+-]?(\d+(?:\.\d+)?)\s?(?:%|percent\b|pct\b|درصد)")


#: a report on published data nearly always names the forecast in its text ("vs 0.2% expected"):
#: that alone does not make it an opinion piece; in the headline it still does
_USUAL_IN_FACTS = frozenset({EventType.ANALYST_OPINION, EventType.RUMOR})


class Verdict(StrEnum):
    PASS = "pass"  # noqa: S105 — a verdict, not a password
    HOLD = "hold"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class Screening:
    verdict: Verdict
    reasons: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "; ".join(self.reasons)


def percents(text: str) -> list[float]:
    """Every percentage stated in the text, as absolute values. Basis points are not percent."""
    return [float(m.group(1)) for m in _PERCENT.finditer(normalize_numbers(text))]


class Screener:
    def __init__(self, config: AppConfig) -> None:
        editorial = config.editorial
        self._markets = config.markets
        self._review = frozenset(editorial.review_events)
        self._allegations = KeywordMatcher(editorial.allegation_words.all())
        self._forbidden = KeywordMatcher(editorial.forbidden_phrases.all())
        self._promo = KeywordMatcher(editorial.promo_phrases.all())
        self._technical = KeywordMatcher(editorial.technical_phrases.all())
        self._roundup = KeywordMatcher(editorial.roundup_phrases.all())
        self._significant = KeywordMatcher(editorial.significant_move_words.all())
        self._promo_tags = _normal_set(editorial.promo_tags)
        self._technical_tags = _normal_set(editorial.technical_tags)
        self._promo_urls = [p.lower() for p in editorial.promo_url_parts]
        self._sensitive = [
            (e.id, KeywordMatcher(e.keywords.all()))
            for e in config.events.events
            if e.id in self._review
        ]

    def screen(
        self, texts: Texts, tags: list[str], url: str, source: SourceConfig, cls: Classification
    ) -> Screening:
        promo = self._promotion(texts, tags, url)
        if promo and not source.is_official:
            return Screening(Verdict.REJECT, promo)
        rejected = self._not_news(texts, tags, url, source, cls)
        if rejected:
            return Screening(Verdict.REJECT, rejected)
        reasons = [*promo, *self._sensitive_reasons(texts, source, cls)]
        return Screening(Verdict.HOLD, reasons) if reasons else Screening(Verdict.PASS)

    def _promotion(self, texts: Texts, tags: list[str], url: str) -> list[str]:
        reasons = [f"promo_tag:{t}" for t in sorted(_normal_set(tags) & self._promo_tags)]
        reasons += [f"promo_url:{p}" for p in self._promo_urls if p in url.lower()]
        hits = [*self._promo.find(texts.title), *self._promo.find(texts.body)]
        return reasons + [f"promo:{h}" for h in dict.fromkeys(hits)]

    def _not_news(
        self,
        texts: Texts,
        tags: list[str],
        url: str,
        source: SourceConfig,
        cls: Classification,
    ) -> list[str]:
        own = _normal_set(tags)
        for tag in sorted(own & (self._technical_tags | _normal_set(source.exclude_tags))):
            return [f"excluded_tag:{tag}"]
        for part in source.exclude_url_parts:
            if part.lower() in url.lower():
                return [f"excluded_url:{part}"]
        for phrase in source.exclude_titles:
            if normalize_for_match(phrase) in texts.title:
                return [f"excluded_title:{phrase}"]
        # judged on the headline: a news item may mention a moving average in passing
        for name, matcher in (("technical", self._technical), ("roundup", self._roundup)):
            hits = matcher.find(texts.title)
            if hits:
                return [f"{name}:{hits[0]}"]
        if cls.market is None:
            return ["not_market_news"]
        if cls.event is EventType.PRICE_MOVE and not source.is_official:
            return self._small_move(texts, cls.market)
        return []

    def _small_move(self, texts: Texts, market_id: str) -> list[str]:
        market = self._markets.get(market_id)
        assert market is not None
        limit = market.price_move_min_percent
        stated = percents(texts.title) or percents(texts.body)
        if stated:
            largest = max(stated)
            return [] if largest >= limit else [f"small_move:{largest:g}%<{limit:g}%"]
        return [] if self._significant.find(texts.title) else ["small_move:size not stated"]

    def _sensitive_reasons(
        self, texts: Texts, source: SourceConfig, cls: Classification
    ) -> list[str]:
        official_fact = source.is_official and cls.event in OFFICIAL_FACTS
        fact = cls.event in OFFICIAL_FACTS
        reasons: dict[str, None] = {}
        if cls.event in self._review:
            reasons[f"event:{cls.event.value}"] = None
        places = [texts.title] if official_fact else [texts.title, texts.body]
        for place in places:
            for event, matcher in self._sensitive:
                if place is texts.body and fact and event in _USUAL_IN_FACTS:
                    continue
                if matcher.find(place):
                    reasons.setdefault(f"event:{event.value}", None)
            for hit in self._allegations.find(place):
                reasons.setdefault(f"allegation:{hit}", None)
        for place in (texts.title, texts.body):  # wording of a signal: never excused
            for hit in self._forbidden.find(place):
                reasons.setdefault(f"forbidden:{hit}", None)
        return list(reasons)


def _normal_set(values: list[str]) -> frozenset[str]:
    return frozenset(normalize_for_match(v) for v in values)
