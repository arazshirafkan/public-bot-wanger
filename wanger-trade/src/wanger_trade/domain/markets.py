"""Rule-based classification (no AI): markets, assets, event type and hashtags.

Deterministic and explainable: every decision keeps the keywords that caused it. An asset
("Bitcoin") also counts for its market. A source's default market is a tie-breaker, never
evidence: an item with no market word at all is not market news, whoever published it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_trade.config.models import AppConfig, AssetConfig, SourceConfig
from wanger_trade.domain.enums import EventType
from wanger_trade.domain.keywords import KeywordMatcher
from wanger_trade.domain.text import normalize_for_match

#: the other side of a trading pair, for ambiguous symbols (LINK/USDT)
_QUOTES = "USD|USDT|USDC|EUR|BTC|ETH"


@dataclass(frozen=True, slots=True)
class Texts:
    """One item in the forms the matchers need: raw (symbols are case-sensitive) + normalized."""

    raw_title: str
    raw_body: str
    title: str
    body: str
    tags: str

    @classmethod
    def of(cls, title: str, body: str, tags: Sequence[str] = ()) -> Texts:
        return cls(
            title,
            body,
            normalize_for_match(title),
            normalize_for_match(body),
            normalize_for_match(" ; ".join(tags)),
        )


@dataclass(frozen=True, slots=True)
class Classification:
    market: str | None  # None: no evidence of any market
    markets: list[str]  # every market with enough evidence, strongest first
    assets: list[str]
    event: EventType
    hashtags: list[str]
    reason: str  # keywords | source_default | dedicated_feed | no_evidence
    scores: dict[str, int] = field(default_factory=dict)
    matched: dict[str, list[str]] = field(default_factory=dict)

    def explain(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "markets": self.markets,
            "assets": self.assets,
            "event": self.event.value,
            "hashtags": self.hashtags,
            "reason": self.reason,
            "scores": self.scores,
            "matched": self.matched,
        }


class AssetMatcher:
    """Finds one asset by its name (keywords) or its symbol (upper case, whole word)."""

    def __init__(self, asset: AssetConfig) -> None:
        self.asset = asset
        self._names = KeywordMatcher([asset.name_en, asset.name_fa, *asset.keywords.all()])
        symbols = "|".join(re.escape(s) for s in [asset.symbol, *asset.symbols])
        cashtag = rf"\$(?:{symbols})(?![\w$])"
        pair = rf"(?<![\w/])(?:{symbols})[/-]?(?:{_QUOTES})(?!\w)"
        bare = rf"(?<![\w$/])(?:{symbols})(?!\w)"
        forms = [cashtag, pair] if asset.ambiguous else [cashtag, pair, bare]
        self._symbol = re.compile("|".join(forms))

    def find(self, raw: str, normalized: str) -> list[str]:
        hits = self._names.find(normalized)
        found = self._symbol.search(raw)
        return [*hits, found.group(0)] if found else hits

    def named(self, normalized: str) -> bool:
        return bool(self._names.find(normalized))


class MarketClassifier:
    def __init__(self, config: AppConfig) -> None:
        self._markets = config.markets
        self._cfg = config.pipeline.classification
        self._market_matchers = [
            (m.id, KeywordMatcher(m.keywords.all())) for m in config.markets.markets
        ]
        self._asset_matchers = [AssetMatcher(a) for a in config.markets.assets]
        self._event_matchers = [
            (e.id, KeywordMatcher(e.keywords.all())) for e in config.events.events
        ]

    def assets_in(self, raw: str) -> set[str]:
        """Every asset the text names (the guard's comparison; no limit, no ranking)."""
        normalized = normalize_for_match(raw)
        return {m.asset.symbol for m in self._asset_matchers if m.find(raw, normalized)}

    def names_in(self, normalized: str) -> set[str]:
        """Assets called by name (not by symbol) in a normalized piece of text."""
        return {m.asset.symbol for m in self._asset_matchers if m.named(normalized)}

    def classify(self, texts: Texts, source: SourceConfig) -> Classification:
        cfg = self._cfg
        matched: dict[str, list[str]] = {}
        scores: dict[str, int] = {}

        def add(market: str, title: int, body: int, tags: int) -> int:
            score = cfg.title_weight * title + cfg.body_weight * body + cfg.tag_weight * tags
            if score:
                scores[market] = scores.get(market, 0) + score
            return score

        for market_id, matcher in self._market_matchers:
            in_title, in_body = matcher.find(texts.title), matcher.find(texts.body)
            in_tags = matcher.find(texts.tags)
            if add(market_id, len(in_title), len(in_body), len(in_tags)):
                matched[f"market:{market_id}"] = list(
                    dict.fromkeys([*in_title, *in_tags, *in_body])
                )
        found: list[tuple[int, int, str]] = []
        for index, finder in enumerate(self._asset_matchers):
            in_title = finder.find(texts.raw_title, texts.title)
            in_body = finder.find(texts.raw_body, texts.body)
            # one asset counts once per place, however many spellings of it appear
            score = add(finder.asset.market, bool(in_title), bool(in_body), 0)
            if score:
                matched[f"asset:{finder.asset.symbol}"] = list(dict.fromkeys(in_title + in_body))
                found.append((-score, index, finder.asset.symbol))
        # assets of the headline; those of the body only when the headline names none
        in_headline = [f for f in found if -f[0] >= cfg.title_weight > 0]
        assets = [symbol for _, _, symbol in sorted(in_headline or found)][: cfg.max_assets]

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        enough = [market for market, score in ranked if score >= cfg.min_market_score]
        default = source.market
        market: str | None = None
        reason = "no_evidence"
        if enough:
            market, reason = enough[0], "keywords"
            lead = scores[market] - scores.get(default or "", 0)
            if default is not None and market != default and lead < cfg.source_default_margin:
                market, reason = default, "source_default"
        elif not source.evidence_required:
            market, reason = default, "dedicated_feed"

        event, event_hits = self._event(texts, source)
        if event_hits:
            matched[f"event:{event.value}"] = event_hits
        return Classification(
            market=market,
            markets=list(dict.fromkeys([*([market] if market else []), *enough])),
            assets=assets,
            event=event,
            hashtags=self.hashtags(market, assets),
            reason=reason,
            scores=dict(ranked),
            matched=matched,
        )

    def _event(self, texts: Texts, source: SourceConfig) -> tuple[EventType, list[str]]:
        """The headline decides; then the feed's own purpose; then the body."""
        for event, matcher in self._event_matchers:
            hits = matcher.find(texts.title)
            if hits:
                return event, hits
        if source.default_event is not None:
            return source.default_event, []
        for event, matcher in self._event_matchers:
            hits = matcher.find(texts.body)
            if hits:
                return event, hits
        return EventType.OTHER, []

    def hashtags(self, market_id: str | None, assets: Sequence[str]) -> list[str]:
        """Assets first (at most 2), then the market. At most ``max_hashtags`` in all."""
        tags: list[str] = []
        for symbol in assets[:2]:
            asset = self._markets.asset(symbol)
            if asset is not None:
                tags.append(asset.hashtag)
        market = self._markets.get(market_id)
        if market is not None:
            tags.append(market.hashtag)
        return list(dict.fromkeys(tags))[: self._cfg.max_hashtags]
