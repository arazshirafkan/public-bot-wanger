"""``sources test``: live-test feeds (robots.txt → fetch → parse → classify a sample).

Read-only, no database needed. A feed that fails is REPORTED, never silently removed
or replaced: the owner decides what to do with it in config/sources.yaml.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from wanger_trade.adapters.feeds.parser import FeedParseError, parse_feed
from wanger_trade.adapters.http.fetcher import FetchError, SafeFetcher
from wanger_trade.adapters.http.robots import RobotsChecker
from wanger_trade.config.models import AppConfig, SourceConfig
from wanger_trade.domain.markets import MarketClassifier, Texts
from wanger_trade.domain.screening import Screener
from wanger_trade.domain.text import html_to_text


@dataclass(slots=True)
class SourceCheck:
    source: SourceConfig
    ok: bool
    status: int | None = None
    entries: int = 0
    dated: int = 0
    newest: datetime | None = None
    robots: str = "-"
    error: str | None = None
    warning: str | None = None
    markets: Counter[str] = field(default_factory=Counter)
    verdicts: Counter[str] = field(default_factory=Counter)
    sample: list[str] = field(default_factory=list)


async def check_source(
    config: AppConfig,
    fetcher: SafeFetcher,
    robots: RobotsChecker | None,
    source: SourceConfig,
    classifier: MarketClassifier,
    screener: Screener,
) -> SourceCheck:
    result = SourceCheck(source=source, ok=False)
    if not source.rss_url:
        result.error = "no rss_url"
        return result
    try:
        if robots is not None:
            decision = await robots.check(source.rss_url)
            result.robots = decision.reason
            if not decision.allowed:
                result.error = f"robots.txt: {decision.reason}"
                return result
        fetched = await fetcher.fetch(source.rss_url)
        result.status = fetched.status
        feed = parse_feed(
            fetched.body,
            fetched.url,
            config.pipeline.ingest.max_entries_per_feed,
            fetched.content_type,
        )
    except (FetchError, FeedParseError) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        return result
    except Exception as exc:  # one broken feed never stops the check of the others
        result.error = f"unexpected {type(exc).__name__}: {str(exc)[:200]}"
        return result
    result.warning = feed.warning
    result.entries = len(feed.entries)
    dates = [e.published for e in feed.entries if e.published is not None]
    result.dated = len(dates)
    result.newest = max(dates) if dates else None
    for entry in feed.entries:
        texts = Texts.of(html_to_text(entry.title), html_to_text(entry.summary_html), entry.tags)
        cls = classifier.classify(texts, source)
        verdict = screener.screen(texts, entry.tags, entry.link or "", source, cls)
        result.markets[cls.market or "none"] += 1
        result.verdicts[verdict.verdict.value] += 1
    result.sample = [html_to_text(e.title)[:90] for e in feed.entries[:2]]
    result.ok = result.entries > 0
    if not result.ok:
        result.error = "the feed has no items"
    return result


async def check_sources(
    config: AppConfig,
    fetcher: SafeFetcher,
    robots: RobotsChecker | None,
    sources: list[SourceConfig],
) -> list[SourceCheck]:
    classifier, screener = MarketClassifier(config), Screener(config)
    semaphore = asyncio.Semaphore(config.pipeline.http.concurrency)

    async def one(source: SourceConfig) -> SourceCheck:
        async with semaphore:
            return await check_source(config, fetcher, robots, source, classifier, screener)

    return list(await asyncio.gather(*(one(s) for s in sources)))
