"""``sources test``: live-test feeds (robots.txt → fetch → parse → classify a sample).

Read-only, no database needed. A feed that fails is REPORTED, never silently removed
or replaced: the owner decides what to do with it in config/sources.yaml.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from wanger_study.config.models import AppConfig, SourceConfig
from wanger_study.core.feeds.parser import FeedParseError, parse_feed
from wanger_study.core.http.fetcher import FetchError, SafeFetcher
from wanger_study.core.http.robots import RobotsChecker
from wanger_study.core.text import html_to_text
from wanger_study.domain.article import Rejected
from wanger_study.domain.freshness import deadline_passed
from wanger_study.domain.normalize import entry_to_draft, url_policy
from wanger_study.services.dedup import DedupService
from wanger_study.services.ingest import IngestService
from wanger_study.services.opportunities import OpportunityService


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
    categories: Counter[str] = field(default_factory=Counter)
    verdicts: Counter[str] = field(default_factory=Counter)
    sample: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)  # one line per item (--details)


async def check_source(
    config: AppConfig,
    fetcher: SafeFetcher,
    robots: RobotsChecker | None,
    source: SourceConfig,
    ingest: IngestService,
    *,
    details: bool = False,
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
    published = [e.published for e in feed.entries if e.published is not None]
    result.dated = len(published)
    result.newest = max(published) if published else None
    now = datetime.now(UTC)
    policy = url_policy(config.pipeline.dedup)
    for entry in feed.entries:
        try:
            draft = entry_to_draft(
                entry, source, now, config.pipeline.ingest, config.pipeline.dedup, policy
            )
        except (Rejected, ValueError):
            result.verdicts["invalid"] += 1
            continue
        found = ingest.assess(draft, source)
        verdict = found.screening.verdict.value
        if verdict != "reject" and deadline_passed(found.cls.category, found.deadlines, now):
            verdict = "expired"
        result.categories[found.cls.category or "none"] += 1
        result.verdicts[verdict] += 1
        if details:
            dates = found.deadlines.signature or "-"
            result.details.append(
                f"{verdict} | {found.cls.category} | {','.join(found.cls.countries)} | {dates} | "
                f"{found.screening.text or '-'} | {draft.title_original[:110]}"
            )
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
    *,
    details: bool = False,
) -> list[SourceCheck]:
    ingest = IngestService(
        config,
        fetcher,
        robots,
        DedupService(config.pipeline.dedup),
        OpportunityService(config),
    )
    semaphore = asyncio.Semaphore(config.pipeline.http.concurrency)

    async def one(source: SourceConfig) -> SourceCheck:
        async with semaphore:
            return await check_source(config, fetcher, robots, source, ingest, details=details)

    return list(await asyncio.gather(*(one(s) for s in sources)))
