"""FETCH → PARSE → NORMALIZE → VALIDATE → CLASSIFY → SCREEN → DEDUPLICATE for RSS sources.

Network work runs concurrently and touches no database; storing then runs source by source,
each in its own transaction, so one broken source can never stop (or roll back) the others.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from wanger_study.config.models import AppConfig, SourceConfig
from wanger_study.core.feed import ParsedFeed
from wanger_study.core.feeds.parser import FeedParseError, parse_feed
from wanger_study.core.http.fetcher import FetchError, FetchResult
from wanger_study.core.http.robots import RobotsChecker, RobotsDecision
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, SourceHealth
from wanger_study.domain.article import ArticleDraft, Rejected, check_draft
from wanger_study.domain.classify import Classification, StudyClassifier, Texts
from wanger_study.domain.deadlines import DeadlineReader, DeadlineSet
from wanger_study.domain.enums import VISA_CATEGORY, ArticleStatus, JobStatus, Stage, Transport
from wanger_study.domain.freshness import on_ingest
from wanger_study.domain.normalize import entry_to_draft, url_policy
from wanger_study.domain.screening import Screener, Screening, Verdict
from wanger_study.ports import FeedFetcher
from wanger_study.services.context import RunContext
from wanger_study.services.dedup import DedupService
from wanger_study.services.health import may_attempt, record_failure, record_success

log = logging.getLogger("wanger_study.ingest")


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


@dataclass(frozen=True, slots=True)
class Assessment:
    cls: Classification
    screening: Screening
    deadlines: DeadlineSet

    def apply(self, article: Article) -> None:
        article.category = self.cls.category
        article.countries = self.cls.countries
        article.levels = self.cls.levels
        article.fields = self.cls.fields
        article.classification = {
            **self.cls.explain(),
            "verdict": self.screening.verdict.value,
            "verdict_reasons": self.screening.reasons,
            "unassigned_dates": self.deadlines.unassigned[:10],
        }


#: what a verdict makes of a fresh item
VERDICT_STATUS = {
    Verdict.HOLD: ArticleStatus.HELD,
    Verdict.REJECT: ArticleStatus.REJECTED,
}


def deadline_passed(category: str | None, deadlines: DeadlineSet, now: datetime) -> bool:
    """An opportunity whose every deadline is over. A visa rule is news after its date as well."""
    return category != VISA_CATEGORY and deadlines.expired(now)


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
        self.classifier = StudyClassifier(config)
        self.deadlines = DeadlineReader(config.deadlines)
        self.screener = Screener(config)

    # ---------------------------------------------------------------- selection
    def due_sources(
        self, ctx: RunContext, health: dict[str, SourceHealth]
    ) -> tuple[list[SourceConfig], dict[str, str]]:
        due: list[SourceConfig] = []
        skipped: dict[str, str] = {}
        now = ctx.now()
        for source in ctx.config.active_sources:
            if source.transport is not Transport.RSS:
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
        assert source.rss_url is not None  # guaranteed by SourceConfig validation
        try:
            if self._robots is not None:
                if not self._robots_fresh(ctx, snap):
                    outcome.robots = await self._robots.check(source.rss_url)
                    if not outcome.robots.allowed:
                        return outcome
                elif snap is not None and snap.robots_allowed is False:
                    outcome.blocked = "disallowed by robots.txt (cached)"
                    return outcome
            outcome.result = await self._fetcher.fetch(
                source.rss_url,
                etag=snap.etag if snap else None,
                last_modified=snap.last_modified if snap else None,
            )
            if not outcome.result.not_modified:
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

    def assess(self, draft: ArticleDraft, source: SourceConfig) -> Assessment:
        """Category, countries, deadlines, and whether it may go out without a human (no AI)."""
        texts = Texts.of(draft.title_original, draft.full_text)
        cls = self.classifier.classify(texts, source)
        deadlines = self.deadlines.read(draft.title_original, draft.full_text)
        screening = self.screener.screen(texts, draft.tags, draft.url, source, cls, deadlines)
        return Assessment(cls, screening, deadlines)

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
        # an entry seen before (every run re-reads the feed) is skipped, unless its deadline moved
        known = await repos.articles.known(source.id, [d.external_id for d in drafts])
        unique: dict[str, ArticleDraft] = {}
        for draft in drafts:
            if draft.external_id in known:
                await self._seen_again(repos, ctx, source, known[draft.external_id], draft, report)
            else:
                unique.setdefault(draft.external_id, draft)

        assessed = {key: self.assess(draft, source) for key, draft in unique.items()}
        statuses: dict[str, tuple[ArticleStatus, str | None]] = {}
        fresh: list[ArticleDraft] = []
        for draft in unique.values():
            status, reason = on_ingest(
                draft.effective_time,
                now,
                first_fetch=first_fetch,
                max_age_hours=cfg.publish.max_article_age_hours,
            )
            verdict = assessed[draft.external_id].screening
            passed = deadline_passed(
                assessed[draft.external_id].cls.category,
                assessed[draft.external_id].deadlines,
                now,
            )
            if status is ArticleStatus.NEW and verdict.verdict is not Verdict.REJECT and passed:
                status, reason = ArticleStatus.EXPIRED, "the deadline has passed"
            elif status is ArticleStatus.NEW and verdict.verdict in VERDICT_STATUS:
                status, reason = VERDICT_STATUS[verdict.verdict], verdict.text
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
            found = assessed[draft.external_id]
            key = found.deadlines.signature
            hit = await self._dedup.check(repos, draft)
            changed: int | None = None
            if status in (ArticleStatus.NEW, ArticleStatus.HELD):
                if hit is not None and key and key != hit.deadline_key:
                    changed, hit = hit.original_id, None
                elif hit is None:
                    changed = self._dedup.other_deadline(draft, key)
            if changed is not None:  # never a second post, never silently dropped: the owner
                status, reason = (
                    ArticleStatus.HELD,
                    _reasons(f"deadline_changed:#{changed}", reason),
                )
            article = await repos.articles.insert(draft, status, now, reason=_cut(reason))
            found.apply(article)
            await repos.deadlines.replace(article, found.deadlines, now)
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

    async def _seen_again(
        self,
        repos: Repositories,
        ctx: RunContext,
        source: SourceConfig,
        article: Article,
        draft: ArticleDraft,
        report: SourceReport,
    ) -> None:
        """The source edited an entry we know. Only a changed deadline matters.

        Waiting (or expired) items go to the owner: an earlier approval, Persian text or card was
        for the old version and no longer counts. A post that is already out stays as it is and
        the change is recorded; the correction reply is Phase 3.
        """
        if draft.content_hash == article.hash:
            return
        found = self.assess(draft, source)
        if found.deadlines.signature == article.deadline_key:
            return
        now = ctx.now()
        before = article.deadline_key
        await repos.deadlines.replace(article, found.deadlines, now)
        article.title_original = draft.title_original
        article.description_original = draft.description_original
        article.content_original = draft.content_original
        article.hash = draft.content_hash
        article.simhash = draft.simhash
        article.token_count = draft.token_count
        article.title_key = draft.title_key
        status = ArticleStatus(article.status)
        if status in WAITING:
            article.summary_id = None
            article.approved_by = article.approved_at = None
            await repos.jobs.drop(article.id, [Stage.AI, Stage.PUBLISH])
            await repos.articles.set_status(
                article,
                ArticleStatus.HELD,
                now,
                _reasons("deadline_changed", found.screening.text),
            )
        elif status in ON_CHANNEL:
            await repos.articles.set_status(
                article, status, now, "deadline_changed after posting: correction due"
            )
        report.counts["deadline_changed"] = report.counts.get("deadline_changed", 0) + 1
        await ctx.event(
            repos,
            "warning",
            "deadline_changed",
            source=source.id,
            article=article.id,
            status=status.value,
            before=before[:200],
            after=found.deadlines.signature[:200],
        )


#: a changed deadline sends these to the owner
WAITING = frozenset(
    {
        ArticleStatus.NEW,
        ArticleStatus.AI_PENDING,
        ArticleStatus.QUEUED,
        ArticleStatus.HELD,
        ArticleStatus.EXPIRED,
    }
)
#: people have seen (or may have seen) the old deadline
ON_CHANNEL = frozenset({ArticleStatus.PUBLISHED, ArticleStatus.UNCERTAIN})


def _reasons(first: str, rest: str | None) -> str:
    return "; ".join(part for part in (first, rest) if part)


def _cut(reason: str | None) -> str | None:
    return reason[:300] if reason else None
