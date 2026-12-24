"""``sources test``: live-test feeds (robots.txt → fetch → parse → classify a sample).

Read-only, no database needed. A feed that fails is REPORTED, never silently removed
or replaced: the owner decides what to do with it in config/sources.yaml.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from wanger_gaming.adapters.feeds.gamerpower import parse_giveaways
from wanger_gaming.adapters.feeds.parser import FeedParseError, parse_feed
from wanger_gaming.adapters.http.fetcher import FetchError, SafeFetcher
from wanger_gaming.adapters.http.robots import RobotsChecker
from wanger_gaming.config.models import AppConfig, SourceConfig
from wanger_gaming.domain.gaming import GamingClassifier
from wanger_gaming.domain.text import html_to_text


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
    decisions: Counter[str] = field(default_factory=Counter)
    sample: list[str] = field(default_factory=list)


async def check_source(
    config: AppConfig,
    fetcher: SafeFetcher,
    robots: RobotsChecker | None,
    source: SourceConfig,
    classifier: GamingClassifier,
) -> SourceCheck:
    result = SourceCheck(source=source, ok=False)
    url = source.fetch_url
    if not url:
        api = source.api_config is not None
        result.error = "checked with `calendar-check` (needs a key)" if api else "no rss_url"
        return result
    try:
        if source.api_config is not None:
            result.robots = "documented API"
        elif robots is not None:
            decision = await robots.check(url)
            result.robots = decision.reason
            if not decision.allowed:
                result.error = f"robots.txt: {decision.reason}"
                return result
        fetched = await fetcher.fetch(url)
        result.status = fetched.status
        if source.api_config is not None:
            feed = parse_giveaways(fetched.body, config.pipeline.giveaways, datetime.now(UTC))
        else:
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
        cls = classifier.classify(
            html_to_text(entry.title),
            html_to_text(entry.summary_html),
            entry.tags,
            language=source.language,
            scope=source.scope,
        )
        result.decisions[cls.decision.value] += 1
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
    classifier = GamingClassifier(config.gaming, config.pipeline.classification)
    semaphore = asyncio.Semaphore(config.pipeline.http.concurrency)

    async def one(source: SourceConfig) -> SourceCheck:
        async with semaphore:
            return await check_source(config, fetcher, robots, source, classifier)

    return list(await asyncio.gather(*(one(s) for s in sources)))
