"""FETCH → PARSE → NORMALIZE → VALIDATE → CLASSIFY (gaming) → DEDUPLICATE for RSS sources.

Network work runs concurrently and touches no database; storing then runs source by source,
each in its own transaction, so one broken source can never stop (or roll back) the others.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from wanger_gaming.adapters.feeds.gamerpower import parse_giveaways
from wanger_gaming.adapters.feeds.parser import FeedParseError, parse_feed
from wanger_gaming.adapters.http.fetcher import FetchError, FetchResult
from wanger_gaming.adapters.http.robots import RobotsChecker, RobotsDecision
from wanger_gaming.config.models import AppConfig, SourceConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import SourceHealth
from wanger_gaming.domain.article import ArticleDraft, Rejected, check_draft
from wanger_gaming.domain.enums import ArticleStatus, Decision, JobStatus, Stage
from wanger_gaming.domain.feed import ParsedFeed
from wanger_gaming.domain.freshness import on_ingest
from wanger_gaming.domain.gaming import GamingClassification, GamingClassifier
from wanger_gaming.domain.normalize import entry_to_draft, url_policy
from wanger_gaming.ports import FeedFetcher
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.dedup import DedupService
from wanger_gaming.services.health import may_attempt, record_failure, record_success

log = logging.getLogger("wanger_gaming.ingest")

#: what a fresh item becomes when the rules do not let it through
NOT_PUBLISHED = {
    Decision.IRRELEVANT: ArticleStatus.IRRELEVANT,
    Decision.FILTERED: ArticleStatus.FILTERED,
    Decision.HELD: ArticleStatus.HELD,
}


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """What the network phase may know about a source (read before, no DB during fetching)."""

    etag: str | None
    last_modified: str | None
    robots_allowed: bool | None
    robots_checked_at: datetime | None

    @classmethod
    def of(cls, row: SourceHealth) -> HealthSnapshot:
        return cls(row.etag, row.last_modified, row.robots_allowed, row.robots_checked_at)


@dataclass(slots=True)
class SourceFetch:
    source: SourceConfig
    started_at: datetime
    result: FetchResult | None = None
    feed: ParsedFeed | None = None
    error: str | None = None
    robots: RobotsDecision | None = None  # a fresh robots.txt decision (to be cached)
    blocked: str | None = None  # skipped because of a cached robots.txt decision


@dataclass(slots=True)
class SourceReport:
    source_id: str
    ok: bool
    entries: int = 0
    new: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    error: str | None = None


class IngestService:
    def __init__(
        self,
        config: AppConfig,
        fetcher: FeedFetcher,
        robots: RobotsChecker | None,
        dedup: DedupService,
    ) -> None:
        self._cfg = config
        self._fetcher = fetcher
        self._robots = robots
        self._dedup = dedup
        self._policy = url_policy(config.pipeline.dedup)
        self.classifier = GamingClassifier(config.gaming, config.pipeline.classification)

    # ---------------------------------------------------------------- selection
    def due_sources(
        self, ctx: RunContext, health: dict[str, SourceHealth]
    ) -> tuple[list[SourceConfig], dict[str, str]]:
        due: list[SourceConfig] = []
        skipped: dict[str, str] = {}
        now = ctx.now()
        for source in ctx.config.active_sources:
            if source.fetch_url is None:
                continue
            if ctx.only_sources is not None and source.id not in ctx.only_sources:
                continue
            row = health.get(source.id)
            if row is not None:
                allowed, reason = may_attempt(row, source, now)
                if not allowed and ctx.only_sources is None:
                    skipped[source.id] = reason
                    continue
            due.append(source)
        due.sort(key=lambda s: -s.priority)
        return due, skipped

    # ---------------------------------------------------------------- network phase
    async def fetch_all(
        self, ctx: RunContext, sources: list[SourceConfig], snapshots: dict[str, HealthSnapshot]
    ) -> list[SourceFetch]:
        semaphore = asyncio.Semaphore(self._cfg.pipeline.http.concurrency)

        async def one(source: SourceConfig) -> SourceFetch:
            async with semaphore:
                return await self.fetch_one(ctx, source, snapshots.get(source.id))

        return list(await asyncio.gather(*(one(s) for s in sources)))

    async def fetch_one(
        self, ctx: RunContext, source: SourceConfig, snap: HealthSnapshot | None
    ) -> SourceFetch:
        outcome = SourceFetch(source=source, started_at=ctx.now())
        url = source.fetch_url
        assert url is not None  # due_sources takes no other
        try:
            # a documented API is used by its own written permission (ADR-028)
            if self._robots is not None and source.api_config is None:
                if not self._robots_fresh(ctx, snap):
                    outcome.robots = await self._robots.check(url)
                    if not outcome.robots.allowed:
                        return outcome
                elif snap is not None and snap.robots_allowed is False:
                    outcome.blocked = "disallowed by robots.txt (cached)"
                    return outcome
            outcome.result = await self._fetcher.fetch(
                url,
                etag=snap.etag if snap else None,
                last_modified=snap.last_modified if snap else None,
            )
            if outcome.result.not_modified:
                pass
            elif source.api_config is not None:
                outcome.feed = parse_giveaways(
                    outcome.result.body, self._cfg.pipeline.giveaways, ctx.now()
                )
            else:
                outcome.feed = parse_feed(
                    outcome.result.body,
                    outcome.result.url,
                    self._cfg.pipeline.ingest.max_entries_per_feed,
                    outcome.result.content_type,
                )
        except (FetchError, FeedParseError) as exc:
            outcome.error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # isolation: nothing from one source escapes
            outcome.error = f"unexpected {type(exc).__name__}: {str(exc)[:200]}"
            log.exception("source_fetch_crashed", extra={"source": source.id})
        return outcome

    def _robots_fresh(self, ctx: RunContext, snap: HealthSnapshot | None) -> bool:
        if snap is None or snap.robots_checked_at is None or snap.robots_allowed is None:
            return False
        age = ctx.now() - snap.robots_checked_at
        return age < timedelta(hours=self._cfg.pipeline.http.robots_cache_hours)

    def _classify(self, draft: ArticleDraft, source: SourceConfig) -> GamingClassification:
        """The gaming rules (no AI), for every stored item (baseline included)."""
        return self.classifier.classify(
            draft.title_original,
            draft.body_text,
            draft.tags,
            language=source.language,
            scope=source.scope,
        )

    # ---------------------------------------------------------------- storing phase
    async def store(self, repos: Repositories, ctx: RunContext, fetch: SourceFetch) -> SourceReport:
        source = fetch.source
        now = ctx.now()
        health = await repos.sources.health(source.id, now)
        if fetch.robots is not None:
            health.robots_allowed = fetch.robots.allowed
            health.robots_reason = fetch.robots.reason[:200]
            health.robots_checked_at = now
            if not fetch.robots.allowed:
                health.last_attempt_at = now
                await ctx.event(
                    repos,
                    "warning",
                    "source_blocked_by_robots",
                    source=source.id,
                    reason=fetch.robots.reason,
                )
                return SourceReport(source.id, ok=False, error=fetch.robots.reason)
        if fetch.blocked is not None:
            return SourceReport(source.id, ok=False, error=fetch.blocked)
        if fetch.error is not None:
            opened = record_failure(health, now, fetch.error, self._cfg.pipeline.circuit_breaker)
            await ctx.event(
                repos,
                "warning",
                "source_failed",
                source=source.id,
                error=fetch.error,
                circuit_opened=opened,
                consecutive_failures=health.consecutive_failures,
            )
            return SourceReport(source.id, ok=False, error=fetch.error)
        assert fetch.result is not None
        health.etag = (fetch.result.etag or "")[:512] or None
        health.last_modified = (fetch.result.last_modified or "")[:128] or None
        if fetch.result.not_modified or fetch.feed is None:
            record_success(health, now, items=0, new=0)
            return SourceReport(source.id, ok=True)

        await repos.offers.store(fetch.feed.offers, now)
        first_fetch = health.total_successes == 0
        report = await self._store_entries(repos, ctx, source, fetch.feed, first_fetch)
        record_success(health, now, items=len(fetch.feed.entries), new=report.new)
        if first_fetch:
            report.counts["first_fetch"] = 1
        if fetch.feed.warning:
            report.counts["malformed_but_usable"] = 1
        return report

    async def _store_entries(
        self,
        repos: Repositories,
        ctx: RunContext,
        source: SourceConfig,
        feed: ParsedFeed,
        first_fetch: bool,
    ) -> SourceReport:
        cfg = self._cfg.pipeline
        now = ctx.now()
        report = SourceReport(source.id, ok=True, entries=len(feed.entries))
        drafts: list[ArticleDraft] = []
        for entry in feed.entries:
            try:
                draft = entry_to_draft(entry, source, now, cfg.ingest, cfg.dedup, self._policy)
                drafts.append(check_draft(draft, cfg.ingest))
            except Rejected as exc:
                key = f"rejected:{exc.reason}"
                report.counts[key] = report.counts.get(key, 0) + 1
            except ValueError as exc:  # pydantic validation of untrusted feed data
                report.counts["rejected:invalid"] = report.counts.get("rejected:invalid", 0) + 1
                log.debug("entry_invalid", extra={"source": source.id, "error": str(exc)[:200]})
        # the same entry seen again (every run re-reads the feed) is simply skipped
        known = await repos.articles.known_external_ids(source.id, [d.external_id for d in drafts])
        unique: dict[str, ArticleDraft] = {}
        for draft in drafts:
            if draft.external_id not in known:
                unique.setdefault(draft.external_id, draft)

        statuses: dict[str, tuple[ArticleStatus, str | None]] = {}
        fresh: list[ArticleDraft] = []
        classes = {key: self._classify(draft, source) for key, draft in unique.items()}
        for draft in unique.values():
            status, reason = on_ingest(
                draft.effective_time,
                now,
                first_fetch=first_fetch,
                max_age_hours=cfg.publish.max_article_age_hours,
            )
            found = classes[draft.external_id]
            if status is ArticleStatus.NEW and found.decision in NOT_PUBLISHED:
                status, reason = NOT_PUBLISHED[found.decision], found.reason
            statuses[draft.external_id] = (status, reason)
            if status is ArticleStatus.NEW:
                fresh.append(draft)
        # anti-spam: an abnormal burst from one source is throttled (newest items kept)
        allowance = source.rate_limit.max_new_items_per_hour - await repos.articles.count_new_since(
            source.id, now - timedelta(hours=1)
        )
        fresh.sort(key=lambda d: d.effective_time, reverse=True)
        for index, draft in enumerate(fresh):
            if index >= max(0, allowance):
                statuses[draft.external_id] = (ArticleStatus.THROTTLED, "source burst limit")
        if len(fresh) > max(0, allowance):
            await ctx.event(
                repos,
                "warning",
                "source_throttled",
                source=source.id,
                fresh=len(fresh),
                allowance=allowance,
            )

        for draft in sorted(unique.values(), key=lambda d: d.effective_time):
            status, reason = statuses[draft.external_id]
            hit = await self._dedup.check(repos, draft)
            article = await repos.articles.insert(
                draft, status, now, reason=reason, classification=classes[draft.external_id]
            )
            if hit is not None:
                await repos.articles.mark_duplicate(
                    article, hit.original_id, hit.level, hit.kind, now, hit.score
                )
                status = ArticleStatus.DUPLICATE
            self._dedup.index.add(article)
            await repos.jobs.record(
                article.id,
                Stage.INGEST,
                JobStatus.DONE,
                ctx.run_id,
                now,
                details={"status": status.value, "dedup": hit.kind if hit else None},
            )
            report.counts[status.value] = report.counts.get(status.value, 0) + 1
            if status is ArticleStatus.NEW:
                report.new += 1
        return report
