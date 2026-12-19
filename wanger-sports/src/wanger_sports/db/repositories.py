"""All SQL lives here (ORM / parameterized statements only — never string-built SQL)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_sports.config.models import GlossaryEntry, SourceConfig, SportsFile
from wanger_sports.db.tables import (
    AIRun,
    Article,
    Channel,
    Claim,
    Evidence,
    InjuryRecord,
    Match,
    NameGlossary,
    ProcessingJob,
    PublishedPost,
    ReviewRequest,
    Setting,
    Source,
    SourceHealth,
    SourceReliabilityHistory,
    Sport,
    Standing,
    StoryCluster,
    Summary,
    SuspensionRecord,
    SystemLog,
    Team,
    TelegramUpdate,
    TransferRecord,
    TrendingTopic,
)
from wanger_sports.domain.article import ArticleDraft
from wanger_sports.domain.enums import (
    ArticleStatus,
    ChannelRole,
    DedupLevel,
    JobStatus,
    PostStatus,
    Stage,
)
from wanger_sports.domain.matches import FINISHED, MatchData, StandingRow, TeamRef
from wanger_sports.domain.text import normalize_for_match

LOCK_PREFIX = "lock:"


def _insert(session: AsyncSession, table: Any) -> Any:
    """INSERT with the dialect's ON CONFLICT support (PostgreSQL in production, SQLite in tests)."""
    name = session.get_bind().dialect.name
    if name == "postgresql":
        return postgresql.insert(table)
    if name == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"unsupported database dialect: {name}")


def _dialect(session: AsyncSession) -> str:
    return session.get_bind().dialect.name


def advisory_key(name: str) -> int:
    """A stable signed 64-bit key for ``pg_advisory_xact_lock`` (no hashtext: version-proof)."""
    digest = hashlib.blake2b(f"wanger_sports:{name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


# --------------------------------------------------------------------------------------------


class SettingsRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str, default: Any = None) -> Any:
        row = await self.s.get(Setting, key)
        return default if row is None else row.value

    async def set(self, key: str, value: Any, now: datetime) -> None:
        stmt = _insert(self.s, Setting).values(key=key, value=value, updated_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"], set_={"value": stmt.excluded.value, "updated_at": now}
        )
        await self.s.execute(stmt)


class LockRepo:
    """Lease locks stored in ``settings`` (``lock:<name>``).

    Acquisition is serialized by a transaction-scoped advisory lock on PostgreSQL (safe behind
    the PgBouncer poolers of Neon/Supabase, unlike a session-level advisory lock) and by
    ``BEGIN IMMEDIATE`` on SQLite. A crashed holder's lease simply expires.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def acquire(self, name: str, holder: str, now: datetime, ttl: timedelta) -> bool:
        if _dialect(self.s) == "postgresql":
            await self.s.execute(sa.select(sa.func.pg_advisory_xact_lock(advisory_key(name))))
        key = LOCK_PREFIX + name
        row = await self.s.get(Setting, key, populate_existing=True)
        if row is not None and isinstance(row.value, dict):
            expires = datetime.fromisoformat(str(row.value.get("expires_at")))
            if row.value.get("holder") != holder and expires > now:
                return False
        value = {
            "holder": holder,
            "acquired_at": now.isoformat(),
            "expires_at": (now + ttl).isoformat(),
        }
        await SettingsRepo(self.s).set(key, value, now)
        return True

    async def holder(self, name: str) -> dict[str, Any] | None:
        value = await SettingsRepo(self.s).get(LOCK_PREFIX + name)
        return value if isinstance(value, dict) else None

    async def release(self, name: str, holder: str) -> None:
        current = await self.holder(name)
        if current is not None and current.get("holder") == holder:
            await self.s.execute(sa.delete(Setting).where(Setting.key == LOCK_PREFIX + name))


class SportRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, sports: SportsFile, now: datetime) -> int:
        """Mirror config/sports.yaml into ``sports`` (a removed sport stays, inactive)."""
        for sport in sports.sports:
            values = {
                "name_en": sport.name_en,
                "name_fa": sport.name_fa,
                "hashtag": sport.hashtag,
                "active": sport.active,
                "weight": sport.weight,
                "competitions": [
                    c.model_dump(mode="json", exclude={"keywords"}) for c in sport.competitions
                ],
                "updated_at": now,
            }
            stmt = _insert(self.s, Sport).values(id=sport.id, created_at=now, **values)
            await self.s.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=values))
        ids = [s.id for s in sports.sports]
        await self.s.execute(
            sa.update(Sport).where(Sport.id.not_in(ids)).values(active=False, updated_at=now)
        )
        return len(ids)

    async def all(self) -> list[Sport]:
        return list((await self.s.scalars(sa.select(Sport).order_by(Sport.id))).all())


class SourceRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, configs: Sequence[SourceConfig], now: datetime) -> int:
        """Mirror config/sources.yaml (the seed file) into ``sources``.

        A source removed from the file stays in the table, inactive (its articles keep their
        reference). ``reliability_score`` comes from the file only: a human decides it.
        """
        known = {
            sid: score
            for sid, score in (
                await self.s.execute(sa.select(Source.id, Source.reliability_score))
            ).all()
        }
        for cfg in configs:
            if known.get(cfg.id) != cfg.reliability_score:  # Phase 6: a human changed it
                self.s.add(
                    SourceReliabilityHistory(
                        source_id=cfg.id,
                        old_score=known.get(cfg.id),
                        new_score=cfg.reliability_score,
                        changed_at=now,
                    )
                )
            data = cfg.model_dump(mode="json")
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            values = {
                "name": cfg.name,
                "domain": cfg.domain,
                "country": cfg.country,
                "language": cfg.language,
                "sport": cfg.sport,
                "league": cfg.league,
                "source_type": cfg.source_type.value,
                "transport": cfg.transport.value,
                "reliability_score": cfg.reliability_score,
                "active": cfg.active,
                "inactive_reason": cfg.inactive_reason,
                "rss_url": cfg.rss_url,
                "api_config": cfg.api_config,
                "scraping_config": cfg.scraping_config,
                "rate_limit": cfg.rate_limit.model_dump(),
                "priority": cfg.priority,
                "in_config": True,
                "config_hash": digest,
                "updated_at": now,
            }
            stmt = _insert(self.s, Source).values(id=cfg.id, created_at=now, **values)
            await self.s.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=values))
        ids = [c.id for c in configs]
        await self.s.execute(
            sa.update(Source)
            .where(Source.id.not_in(ids), Source.in_config.is_(True))
            .values(
                in_config=False, active=False, inactive_reason="removed from config", updated_at=now
            )
        )
        return len(ids)

    async def health(self, source_id: str, now: datetime) -> SourceHealth:
        row = await self.s.get(SourceHealth, source_id)
        if row is None:
            row = SourceHealth(
                source_id=source_id,
                state="closed",
                consecutive_failures=0,
                total_failures=0,
                total_successes=0,
                updated_at=now,
            )
            self.s.add(row)
            await self.s.flush()
        return row

    async def all_health(self) -> dict[str, SourceHealth]:
        rows = (await self.s.scalars(sa.select(SourceHealth))).all()
        return {r.source_id: r for r in rows}

    async def all_sources(self) -> list[Source]:
        return list((await self.s.scalars(sa.select(Source).order_by(Source.id))).all())

    async def reliability_history(
        self, source_id: str | None = None, limit: int = 20
    ) -> list[SourceReliabilityHistory]:
        stmt = sa.select(SourceReliabilityHistory)
        if source_id is not None:
            stmt = stmt.where(SourceReliabilityHistory.source_id == source_id)
        stmt = stmt.order_by(SourceReliabilityHistory.id.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def outcomes_since(self, since: datetime) -> dict[str, dict[str, int]]:
        """Per source: how many of its items were published, rejected by a human, sent to a
        human, merged … since ``since`` (the input of the reliability suggestion)."""
        stmt = (
            sa.select(Article.source_id, Article.status, sa.func.count())
            .where(Article.fetched_at >= since)
            .group_by(Article.source_id, Article.status)
        )
        out: dict[str, dict[str, int]] = {}
        for source_id, status, count in (await self.s.execute(stmt)).all():
            out.setdefault(source_id, {})[status] = int(count)
        return out


class ChannelRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def ensure(self, chat_key: str, role: ChannelRole, name: str, now: datetime) -> Channel:
        """The channel row for a chat (created on first use; role/name follow the env)."""
        stmt = _insert(self.s, Channel).values(
            telegram_chat_id=chat_key,
            name=name,
            role=role.value,
            active=True,
            sports=[],
            leagues=[],
            categories=[],
            language="fa",
            created_at=now,
            updated_at=now,
        )
        await self.s.execute(
            stmt.on_conflict_do_update(
                index_elements=["telegram_chat_id"],
                set_={"role": role.value, "name": name, "updated_at": now},
            )
        )
        row = await self.s.scalar(
            sa.select(Channel)
            .where(Channel.telegram_chat_id == chat_key)
            .execution_options(populate_existing=True)
        )
        assert row is not None
        return row

    async def all(self) -> list[Channel]:
        return list((await self.s.scalars(sa.select(Channel).order_by(Channel.id))).all())

    async def by_key(self, chat_key: str) -> Channel | None:
        return await self.s.scalar(sa.select(Channel).where(Channel.telegram_chat_id == chat_key))


@dataclass(frozen=True, slots=True)
class NearCandidate:
    article_id: int
    simhash: int | None
    token_count: int
    title_key: str
    original_id: int


class ArticleRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, article_id: int | None) -> Article | None:
        return None if article_id is None else await self.s.get(Article, article_id)

    async def known_external_ids(self, source_id: str, external_ids: Sequence[str]) -> set[str]:
        if not external_ids:
            return set()
        rows = await self.s.scalars(
            sa.select(Article.external_id).where(
                Article.source_id == source_id, Article.external_id.in_(list(external_ids))
            )
        )
        return set(rows.all())

    async def insert(
        self, draft: ArticleDraft, status: ArticleStatus, now: datetime, *, reason: str | None
    ) -> Article:
        article = Article(
            source_id=draft.source_id,
            transport=draft.transport.value,
            external_id=draft.external_id,
            url=draft.url,
            canonical_url=draft.canonical_url,
            url_key=draft.url_key,
            title_original=draft.title_original,
            description_original=draft.description_original,
            content_original=draft.content_original,
            author=draft.author,
            published_at=draft.published_at,
            fetched_at=draft.fetched_at,
            effective_at=draft.effective_time,
            language=draft.language,
            country=draft.country,
            tags=draft.tags,
            image_url=draft.image_url,
            hash=draft.content_hash,
            simhash=draft.simhash,
            token_count=draft.token_count,
            title_key=draft.title_key,
            status=status.value,
            status_reason=reason,
            created_at=now,
            updated_at=now,
        )
        self.s.add(article)
        await self.s.flush()
        return article

    async def exact_match(
        self, url_key: str, content_hash: str | None, min_tokens: int, token_count: int
    ) -> tuple[Article, str] | None:
        """Level 1: the oldest article with the same URL key, else the same content hash."""
        found = await self.s.scalar(
            sa.select(Article).where(Article.url_key == url_key).order_by(Article.id).limit(1)
        )
        if found is not None:
            return found, "url"
        if content_hash and token_count >= min_tokens:
            found = await self.s.scalar(
                sa.select(Article).where(Article.hash == content_hash).order_by(Article.id).limit(1)
            )
            if found is not None:
                return found, "content"
        return None

    async def near_candidates(self, since: datetime, limit: int) -> list[NearCandidate]:
        rows = await self.s.execute(
            sa.select(
                Article.id,
                Article.simhash,
                Article.token_count,
                Article.title_key,
                Article.duplicate_of_id,
            )
            .where(Article.fetched_at >= since)
            .order_by(Article.id.desc())
            .limit(limit)
        )
        return [
            NearCandidate(
                article_id=r[0],
                simhash=r[1],
                token_count=r[2],
                title_key=r[3],
                original_id=r[4] or r[0],
            )
            for r in rows.all()
        ]

    async def by_status(self, status: ArticleStatus, limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.status == status.value)
            .order_by(Article.effective_at.asc(), Article.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def recent_by_status(self, status: str, limit: int) -> list[Article]:
        """Phase 7 dashboard: the newest items with this status."""
        stmt = (
            sa.select(Article)
            .where(Article.status == status)
            .order_by(Article.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def count_new_since(self, source_id: str, since: datetime) -> int:
        """Items counted against the source's hourly burst limit."""
        counted = [
            ArticleStatus.NEW,
            ArticleStatus.AI_PENDING,
            ArticleStatus.PENDING_REVIEW,
            ArticleStatus.HELD,
            ArticleStatus.REJECTED,
            ArticleStatus.QUEUED,
            ArticleStatus.PUBLISHED,
            ArticleStatus.PREVIEWED,
        ]
        result = await self.s.scalar(
            sa.select(sa.func.count())
            .select_from(Article)
            .where(
                Article.source_id == source_id,
                Article.fetched_at >= since,
                Article.status.in_([s.value for s in counted]),
            )
        )
        return int(result or 0)

    async def recent(self, statuses: Sequence[ArticleStatus], limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.status.in_([s.value for s in statuses]))
            .order_by(Article.effective_at.desc(), Article.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def set_status(
        self, article: Article, status: ArticleStatus, now: datetime, reason: str | None = None
    ) -> None:
        article.status = status.value
        article.status_reason = reason[:300] if reason else None
        article.updated_at = now
        await self.s.flush()

    async def mark_duplicate(
        self,
        article: Article,
        original_id: int,
        level: DedupLevel,
        kind: str,
        now: datetime,
        score: float | None = None,
    ) -> None:
        article.duplicate_of_id = original_id
        article.dedup_level = level.value
        article.dedup_score = score
        await self.set_status(
            article,
            ArticleStatus.DUPLICATE,
            now,
            f"{level.value}/{kind} duplicate of #{original_id}",
        )

    async def status_counts(self, since: datetime | None = None) -> dict[str, int]:
        stmt = sa.select(Article.status, sa.func.count()).group_by(Article.status)
        if since is not None:
            stmt = stmt.where(Article.fetched_at >= since)
        return {status: int(count) for status, count in (await self.s.execute(stmt)).all()}

    async def counts_by(self, column: str, since: datetime) -> dict[str, int]:
        """Phase 6 analytics: new items since ``since`` grouped by sport | source_id |
        event_type."""
        col = {"sport": Article.sport, "source": Article.source_id, "event": Article.event_type}[
            column
        ]
        stmt = (
            sa.select(col, sa.func.count())
            .where(Article.fetched_at >= since)
            .group_by(col)
            .order_by(sa.func.count().desc())
        )
        return {str(k or "—"): int(n) for k, n in (await self.s.execute(stmt)).all()}


def idempotency_key(article_id: int, channel_id: int) -> str:
    return f"article:{article_id}:channel:{channel_id}"


class PostRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str) -> PublishedPost | None:
        return await self.s.scalar(
            sa.select(PublishedPost)
            .where(PublishedPost.idempotency_key == key)
            .execution_options(populate_existing=True)
        )

    async def sent_count(self, since: datetime) -> dict[str, int]:
        """Phase 6 analytics: sent posts since ``since``: news (an article) and other posts."""
        stmt = (
            sa.select(PublishedPost.article_id.is_(None), sa.func.count())
            .where(PublishedPost.status == "sent", PublishedPost.sent_at >= since)
            .group_by(PublishedPost.article_id.is_(None))
        )
        out = {"news": 0, "other": 0}
        for is_other, n in (await self.s.execute(stmt)).all():
            out["other" if is_other else "news"] += int(n)
        return out

    async def sent_articles(
        self, channel_id: int, since: datetime, until: datetime
    ) -> list[tuple[PublishedPost, Article]]:
        """The news posts sent to a channel in [since, until) (Phase 6 digests)."""
        stmt = (
            sa.select(PublishedPost, Article)
            .join(Article, Article.id == PublishedPost.article_id)
            .where(
                PublishedPost.channel_id == channel_id,
                PublishedPost.status == "sent",
                PublishedPost.sent_at >= since,
                PublishedPost.sent_at < until,
            )
            .order_by(PublishedPost.sent_at)
        )
        return [(p, a) for p, a in (await self.s.execute(stmt)).all()]

    async def claim(
        self,
        *,
        article_id: int,
        channel_id: int,
        run_id: str,
        now: datetime,
        max_attempts: int,
    ) -> PublishedPost | None:
        """Atomically take the right to send. None → someone else holds it, or it is done."""
        key = idempotency_key(article_id, channel_id)
        stmt = (
            _insert(self.s, PublishedPost)
            .values(
                idempotency_key=key,
                article_id=article_id,
                channel_id=channel_id,
                status=PostStatus.CLAIMED.value,
                message_ids=[],
                attempts=1,
                claimed_by=run_id,
                claimed_at=now,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing()
            .returning(PublishedPost.id)
        )
        # RETURNING, never rowcount: psycopg's async cursor reports -1 for this statement.
        inserted = (await self.s.execute(stmt)).first()
        if inserted is None:
            # A definite failure may be retried while attempts remain — still one claimant only.
            retried = await self.s.execute(
                sa.update(PublishedPost)
                .where(
                    PublishedPost.idempotency_key == key,
                    PublishedPost.status == PostStatus.FAILED.value,
                    PublishedPost.attempts < max_attempts,
                )
                .values(
                    status=PostStatus.CLAIMED.value,
                    claimed_by=run_id,
                    claimed_at=now,
                    attempts=PublishedPost.attempts + 1,
                    updated_at=now,
                )
                .returning(PublishedPost.id)
            )
            if retried.first() is None:
                return None
        return await self.get(key)

    async def claim_key(
        self, *, key: str, channel_id: int, run_id: str, now: datetime, max_attempts: int = 3
    ) -> PublishedPost | None:
        """Phase 4: a post that is not an article (a match result, the fixtures of a day):
        the same never-twice claim, on its own idempotency key."""
        stmt = (
            _insert(self.s, PublishedPost)
            .values(
                idempotency_key=key,
                article_id=None,
                channel_id=channel_id,
                status=PostStatus.CLAIMED.value,
                message_ids=[],
                attempts=1,
                claimed_by=run_id,
                claimed_at=now,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing()
            .returning(PublishedPost.id)
        )
        if (await self.s.execute(stmt)).first() is None:
            retried = await self.s.execute(
                sa.update(PublishedPost)
                .where(
                    PublishedPost.idempotency_key == key,
                    PublishedPost.status == PostStatus.FAILED.value,
                    PublishedPost.attempts < max_attempts,
                )
                .values(
                    status=PostStatus.CLAIMED.value,
                    claimed_by=run_id,
                    claimed_at=now,
                    attempts=PublishedPost.attempts + 1,
                    updated_at=now,
                )
                .returning(PublishedPost.id)
            )
            if retried.first() is None:
                return None
        return await self.get(key)

    async def finish(
        self,
        post: PublishedPost,
        status: PostStatus,
        now: datetime,
        *,
        message_ids: list[int] | None = None,
        error: str | None = None,
        text: str | None = None,
    ) -> None:
        post.status = status.value
        post.updated_at = now
        if message_ids is not None:
            post.message_ids = message_ids
        if error is not None:
            post.error = error[:2000]
        if text is not None:
            post.text = text
        if status is PostStatus.SENT:
            post.sent_at = now
        await self.s.flush()

    async def stale_claims(self, older_than: datetime) -> list[PublishedPost]:
        stmt = sa.select(PublishedPost).where(
            PublishedPost.status == PostStatus.CLAIMED.value, PublishedPost.claimed_at < older_than
        )
        return list((await self.s.scalars(stmt)).all())

    async def count_by_status(self) -> dict[str, int]:
        stmt = sa.select(PublishedPost.status, sa.func.count()).group_by(PublishedPost.status)
        return {status: int(n) for status, n in (await self.s.execute(stmt)).all()}

    async def all(self) -> list[PublishedPost]:
        return list(
            (await self.s.scalars(sa.select(PublishedPost).order_by(PublishedPost.id))).all()
        )


class JobRepo:
    """``processing_jobs``: the queue (claim with SKIP LOCKED) and the per-stage history."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def record(
        self,
        article_id: int,
        stage: Stage,
        status: JobStatus,
        run_id: str,
        now: datetime,
        *,
        error: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """History of a stage that ran inline (ingest, classify)."""
        stmt = _insert(self.s, ProcessingJob).values(
            article_id=article_id,
            stage=stage.value,
            status=status.value,
            attempts=1,
            available_at=now,
            run_id=run_id,
            error=error,
            details=details,
            created_at=now,
            updated_at=now,
            finished_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["article_id", "stage"],
            set_={
                "status": status.value,
                "attempts": ProcessingJob.attempts + 1,
                "run_id": run_id,
                "error": error,
                "details": details,
                "updated_at": now,
                "finished_at": now,
            },
        )
        await self.s.execute(stmt)

    async def enqueue(
        self, article_id: int, stage: Stage, now: datetime, priority: int, *, reset: bool = False
    ) -> None:
        """Add a pending job. ``reset``: a finished job of the same stage is made pending again
        (an approved item gets its publish job back); a running one is left alone."""
        if reset:
            existing = await self.s.scalar(
                sa.select(ProcessingJob).where(
                    ProcessingJob.article_id == article_id, ProcessingJob.stage == stage.value
                )
            )
            if existing is not None:
                if existing.status != JobStatus.RUNNING.value:
                    existing.status = JobStatus.PENDING.value
                    existing.priority = priority
                    existing.available_at = now
                    existing.updated_at = now
                    existing.finished_at = None
                    await self.s.flush()
                return
        stmt = _insert(self.s, ProcessingJob).values(
            article_id=article_id,
            stage=stage.value,
            status=JobStatus.PENDING.value,
            priority=priority,
            attempts=0,
            available_at=now,
            created_at=now,
            updated_at=now,
        )
        await self.s.execute(stmt.on_conflict_do_nothing(index_elements=["article_id", "stage"]))

    async def claim(
        self, stage: Stage, worker: str, now: datetime, lease: timedelta, limit: int
    ) -> list[ProcessingJob]:
        """Take up to ``limit`` due jobs. Concurrent claimants never get the same row:
        ``FOR UPDATE SKIP LOCKED`` on PostgreSQL (SQLite: one writer at a time anyway)."""
        due = sa.or_(
            sa.and_(
                ProcessingJob.status == JobStatus.PENDING.value, ProcessingJob.available_at <= now
            ),
            sa.and_(
                ProcessingJob.status == JobStatus.RUNNING.value, ProcessingJob.locked_until < now
            ),
        )
        ids = list(
            (
                await self.s.scalars(
                    sa.select(ProcessingJob.id)
                    .where(ProcessingJob.stage == stage.value, due)
                    .order_by(
                        ProcessingJob.priority.desc(),
                        ProcessingJob.available_at.asc(),
                        ProcessingJob.id.asc(),
                    )
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        if not ids:
            return []
        await self.s.execute(
            sa.update(ProcessingJob)
            .where(ProcessingJob.id.in_(ids))
            .values(
                status=JobStatus.RUNNING.value,
                locked_by=worker,
                locked_until=now + lease,
                run_id=worker,
                attempts=ProcessingJob.attempts + 1,
                updated_at=now,
            )
        )
        rows = await self.s.scalars(
            sa.select(ProcessingJob)
            .where(ProcessingJob.id.in_(ids))
            .order_by(
                ProcessingJob.priority.desc(),
                ProcessingJob.available_at.asc(),
                ProcessingJob.id.asc(),
            )
            .execution_options(populate_existing=True)
        )
        return list(rows.all())

    async def finish(
        self,
        job: ProcessingJob,
        status: JobStatus,
        now: datetime,
        *,
        error: str | None = None,
        details: dict[str, Any] | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        """Close a claimed job, or (``retry_at``) put it back as pending for a later run."""
        job.status = JobStatus.PENDING.value if retry_at is not None else status.value
        job.available_at = retry_at or job.available_at
        job.locked_by = None
        job.locked_until = None
        job.error = error[:2000] if error else None
        if details is not None:
            job.details = details
        job.updated_at = now
        job.finished_at = None if retry_at is not None else now
        await self.s.flush()

    async def counts(self, stage: Stage) -> dict[str, int]:
        stmt = (
            sa.select(ProcessingJob.status, sa.func.count())
            .where(ProcessingJob.stage == stage.value)
            .group_by(ProcessingJob.status)
        )
        return {status: int(n) for status, n in (await self.s.execute(stmt)).all()}


class LogRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(
        self,
        level: str,
        event: str,
        now: datetime,
        run_id: str | None,
        context: dict[str, Any] | None = None,
    ) -> None:
        self.s.add(
            SystemLog(
                created_at=now,
                level=level,
                event=event[:100],
                run_id=run_id,
                context=json.loads(json.dumps(context, default=str)) if context else None,
            )
        )
        await self.s.flush()

    async def recent(self, limit: int = 20, levels: Sequence[str] | None = None) -> list[SystemLog]:
        stmt = sa.select(SystemLog).order_by(SystemLog.id.desc()).limit(limit)
        if levels is not None:
            stmt = stmt.where(SystemLog.level.in_(list(levels)))
        return list((await self.s.scalars(stmt)).all())


# ------------------------------------------------------------------------------ Phase 2


class AIRunRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, run: AIRun) -> AIRun:
        self.s.add(run)
        await self.s.flush()
        return run

    async def count_since(self, since: datetime, *, charged_only: bool = True) -> int:
        """Calls since ``since`` (the provider's quota day). Every request counts against the
        provider's quota, failed ones too, except those our own budget refused."""
        stmt = sa.select(sa.func.count()).select_from(AIRun).where(AIRun.started_at >= since)
        if charged_only:
            stmt = stmt.where(AIRun.status != "skipped")
        return int(await self.s.scalar(stmt) or 0)

    async def recent(self, limit: int = 20) -> list[AIRun]:
        stmt = sa.select(AIRun).order_by(AIRun.id.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def usage(self, since: datetime) -> list[AIUsage]:
        """Phase 6 (spec C5): calls, failures, tokens and the estimated cost per operation."""
        failed = sa.func.sum(sa.case((AIRun.status.not_in(["ok", "skipped"]), 1), else_=0))
        stmt = (
            sa.select(
                AIRun.operation,
                sa.func.count(),
                failed,
                sa.func.coalesce(sa.func.sum(AIRun.input_tokens), 0),
                sa.func.coalesce(sa.func.sum(AIRun.output_tokens + AIRun.thinking_tokens), 0),
                sa.func.coalesce(sa.func.sum(AIRun.cost_usd), 0.0),
            )
            .where(AIRun.started_at >= since, AIRun.status != "skipped")
            .group_by(AIRun.operation)
            .order_by(AIRun.operation)
        )
        return [
            AIUsage(str(op), int(n), int(bad or 0), int(i), int(o), float(c))
            for op, n, bad, i, o, c in (await self.s.execute(stmt)).all()
        ]


@dataclass(frozen=True, slots=True)
class AIUsage:
    operation: str
    calls: int
    failed: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class SummaryRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, summary: Summary) -> Summary:
        self.s.add(summary)
        await self.s.flush()
        return summary

    async def get(self, summary_id: int | None) -> Summary | None:
        return None if summary_id is None else await self.s.get(Summary, summary_id)

    async def localized(self, article_id: int, language: str) -> Summary | None:
        """Phase 7: the latest translation of an article (valid or not: never asked twice)."""
        return await self.s.scalar(
            sa.select(Summary)
            .where(
                Summary.article_id == article_id,
                Summary.language == language,
                Summary.origin == "localize",
            )
            .order_by(Summary.id.desc())
            .limit(1)
        )

    async def cached(self, source_hash: str, prompt_version: str) -> Summary | None:
        """A valid AI summary of exactly the same source text and prompt (no second call)."""
        return await self.s.scalar(
            sa.select(Summary)
            .where(
                Summary.source_hash == source_hash,
                Summary.prompt_version == prompt_version,
                Summary.valid.is_(True),
                Summary.origin != "human",
            )
            .order_by(Summary.id.desc())
            .limit(1)
        )


class ReviewRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, request: ReviewRequest) -> ReviewRequest:
        self.s.add(request)
        await self.s.flush()
        return request

    async def needing_cards(self, limit: int) -> list[Article]:
        """Items waiting for a human that have no open card yet, most important first."""
        has_card = (
            sa.select(ReviewRequest.id)
            .where(
                ReviewRequest.article_id == Article.id,
                ReviewRequest.kind == "card",
                ReviewRequest.status == "open",
            )
            .exists()
        )
        stmt = (
            sa.select(Article)
            .where(Article.status == ArticleStatus.PENDING_REVIEW.value, ~has_card)
            .order_by(sa.func.coalesce(Article.importance_score, 0).desc(), Article.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def open_for(self, article_id: int) -> list[ReviewRequest]:
        stmt = sa.select(ReviewRequest).where(
            ReviewRequest.article_id == article_id, ReviewRequest.status == "open"
        )
        return list((await self.s.scalars(stmt)).all())

    async def edit_prompt(self, chat_id: int, message_id: int) -> ReviewRequest | None:
        return await self.s.scalar(
            sa.select(ReviewRequest).where(
                ReviewRequest.kind == "edit_prompt",
                ReviewRequest.status == "open",
                ReviewRequest.chat_id == chat_id,
                ReviewRequest.message_id == message_id,
            )
        )

    async def close(
        self, request: ReviewRequest, outcome: str, now: datetime, by: int | None
    ) -> None:
        request.status = "closed"
        request.outcome = outcome[:32]
        request.closed_at = now
        request.closed_by = by
        await self.s.flush()

    async def waiting(self, statuses: Sequence[ArticleStatus], limit: int) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(Article.status.in_([s.value for s in statuses]))
            .order_by(sa.func.coalesce(Article.importance_score, 0).desc(), Article.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class GlossaryRepo:
    """``name_glossary`` (spec C3). The config file's entries are synced in as origin=config;
    the AI's new names are added as unverified proposals; only an admin verifies."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def all(self) -> list[NameGlossary]:
        return list((await self.s.scalars(sa.select(NameGlossary))).all())

    async def get(self, entry_id: int) -> NameGlossary | None:
        return await self.s.get(NameGlossary, entry_id)

    async def by_key(self, key: str) -> NameGlossary | None:
        return await self.s.scalar(sa.select(NameGlossary).where(NameGlossary.key == key))

    async def sync_config(self, entries: Sequence[GlossaryEntry], now: datetime) -> int:
        """Mirror glossary.yaml. The file wins for its own rows (the owner edits it); a row an
        admin verified in the bot is never un-verified by the file."""
        for entry in entries:
            key = normalize_for_match(entry.original)
            row = await self.by_key(key)
            if row is None:
                self.s.add(
                    NameGlossary(
                        key=key,
                        original_name=entry.original,
                        name_fa=entry.fa,
                        kind=entry.kind,
                        sport=entry.sport,
                        aliases=list(entry.aliases),
                        verified_by_human=entry.verified,
                        origin="config",
                        seen_count=0,
                        created_at=now,
                        updated_at=now,
                    )
                )
            elif row.origin in ("config", "ai") and row.verified_by is None:
                changed = (
                    row.name_fa != entry.fa
                    or row.aliases != list(entry.aliases)
                    or row.verified_by_human != entry.verified
                    or row.origin != "config"
                )
                if changed:
                    row.name_fa, row.aliases = entry.fa, list(entry.aliases)
                    row.verified_by_human, row.origin = entry.verified, "config"
                    row.kind, row.sport, row.updated_at = entry.kind, entry.sport, now
        await self.s.flush()
        return len(entries)

    async def propose(
        self,
        *,
        key: str,
        original: str,
        fa: str,
        kind: str,
        sport: str | None,
        article_id: int,
        now: datetime,
    ) -> bool:
        """An AI proposal for a name the glossary does not know. True when it was new."""
        row = await self.by_key(key)
        if row is not None:
            row.seen_count += 1
            row.updated_at = now
            await self.s.flush()
            return False
        self.s.add(
            NameGlossary(
                key=key,
                original_name=original[:200],
                name_fa=fa[:200],
                kind=kind[:16],
                sport=sport,
                aliases=[],
                verified_by_human=False,
                origin="ai",
                seen_count=1,
                first_article_id=article_id,
                created_at=now,
                updated_at=now,
            )
        )
        await self.s.flush()
        return True

    async def unverified(self, limit: int) -> list[NameGlossary]:
        stmt = (
            sa.select(NameGlossary)
            .where(NameGlossary.verified_by_human.is_(False))
            .order_by(NameGlossary.seen_count.desc(), NameGlossary.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def verify(
        self, row: NameGlossary, admin_id: int, now: datetime, fa: str | None = None
    ) -> None:
        if fa:
            row.name_fa = fa[:200]
        row.verified_by_human = True
        row.verified_by = admin_id
        row.updated_at = now
        await self.s.flush()


class UpdateRepo:
    """``telegram_updates``: the inbox of getUpdates (stored before the offset moves)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def store(
        self,
        raw: Sequence[dict[str, Any]],
        kinds: Sequence[tuple[str, int | None]],
        now: datetime,
    ) -> int:
        stored = 0
        for item, (kind, chat_id) in zip(raw, kinds, strict=True):
            stmt = (
                _insert(self.s, TelegramUpdate)
                .values(
                    update_id=int(item["update_id"]),
                    kind=kind,
                    chat_id=chat_id,
                    payload=item,
                    received_at=now,
                )
                .on_conflict_do_nothing()
                .returning(TelegramUpdate.update_id)
            )
            if (await self.s.execute(stmt)).first() is not None:
                stored += 1
        return stored

    async def pending(self, limit: int = 500) -> list[TelegramUpdate]:
        stmt = (
            sa.select(TelegramUpdate)
            .where(TelegramUpdate.processed_at.is_(None))
            .order_by(TelegramUpdate.update_id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def mark(self, row: TelegramUpdate, outcome: str, now: datetime) -> None:
        row.processed_at = now
        row.outcome = outcome[:64]
        await self.s.flush()


class StoryRepo:
    """Phase 3: story clusters."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, story: StoryCluster) -> StoryCluster:
        self.s.add(story)
        await self.s.flush()
        return story

    async def get(self, story_id: int | None) -> StoryCluster | None:
        return None if story_id is None else await self.s.get(StoryCluster, story_id)

    async def open_since(self, since: datetime, limit: int) -> list[StoryCluster]:
        stmt = (
            sa.select(StoryCluster)
            .where(StoryCluster.last_updated >= since, StoryCluster.status != "closed")
            .order_by(StoryCluster.last_updated.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def recent(self, limit: int = 20) -> list[StoryCluster]:
        stmt = sa.select(StoryCluster).order_by(StoryCluster.last_updated.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def articles(self, story_id: int) -> list[Article]:
        stmt = sa.select(Article).where(Article.story_id == story_id).order_by(Article.id)
        return list((await self.s.scalars(stmt)).all())

    async def published_since(self, since: datetime, limit: int = 300) -> list[StoryCluster]:
        stmt = (
            sa.select(StoryCluster)
            .where(StoryCluster.status == "published", StoryCluster.last_updated >= since)
            .order_by(StoryCluster.last_updated.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def by_player(self, player_key: str, limit: int = 20) -> list[StoryCluster]:
        stmt = (
            sa.select(StoryCluster)
            .where(StoryCluster.player_key == player_key)
            .order_by(StoryCluster.first_seen)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def sent_message(self, article_id: int, channel_id: int) -> int | None:
        """The first Telegram message of an article's sent post in a channel (for replies)."""
        post = await self.s.scalar(
            sa.select(PublishedPost).where(
                PublishedPost.article_id == article_id,
                PublishedPost.channel_id == channel_id,
                PublishedPost.status == PostStatus.SENT.value,
            )
        )
        if post is None or not post.message_ids:
            return None
        return int(post.message_ids[0])


class ClaimRepo:
    """Phase 3: claims and their evidence (spec C6)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, claim: Claim) -> Claim:
        self.s.add(claim)
        await self.s.flush()
        return claim

    async def for_story(self, story_id: int) -> list[Claim]:
        stmt = sa.select(Claim).where(Claim.story_id == story_id).order_by(Claim.id)
        return list((await self.s.scalars(stmt)).all())

    async def add_evidence(
        self,
        *,
        claim_id: int,
        article_id: int,
        source_id: str,
        owner_group: str,
        stance: str,
        excerpt: str,
        now: datetime,
    ) -> bool:
        stmt = (
            _insert(self.s, Evidence)
            .values(
                claim_id=claim_id,
                article_id=article_id,
                source_id=source_id,
                owner_group=owner_group,
                stance=stance,
                excerpt=excerpt[:2000],
                created_at=now,
            )
            .on_conflict_do_nothing()
            .returning(Evidence.id)
        )
        return (await self.s.execute(stmt)).first() is not None

    async def evidence(self, claim_id: int) -> list[Evidence]:
        stmt = sa.select(Evidence).where(Evidence.claim_id == claim_id).order_by(Evidence.id)
        return list((await self.s.scalars(stmt)).all())


class IntelRepo:
    """Phase 3: transfer / injury / suspension records (one per report, idempotent)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _put(self, table: Any, values: dict[str, Any]) -> bool:
        stmt = _insert(self.s, table).values(**values).on_conflict_do_nothing().returning(table.id)
        return (await self.s.execute(stmt)).first() is not None

    async def transfer(self, **values: Any) -> bool:
        return await self._put(TransferRecord, values)

    async def injury(self, **values: Any) -> bool:
        return await self._put(InjuryRecord, values)

    async def suspension(self, **values: Any) -> bool:
        return await self._put(SuspensionRecord, values)

    async def transfers(
        self, *, player_key: str | None = None, since: datetime | None = None, limit: int = 50
    ) -> list[TransferRecord]:
        stmt = sa.select(TransferRecord)
        if player_key:
            stmt = stmt.where(TransferRecord.player_key == player_key)
        if since is not None:
            stmt = stmt.where(TransferRecord.reported_at >= since)
        stmt = stmt.order_by(TransferRecord.reported_at.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())

    async def injuries(self, since: datetime, limit: int = 50) -> list[InjuryRecord]:
        stmt = (
            sa.select(InjuryRecord)
            .where(InjuryRecord.reported_at >= since)
            .order_by(InjuryRecord.reported_at.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class SportsDataRepo:
    """Phase 4: teams, matches and standings from the data provider."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _team(self, provider: str, sport: str, team: TeamRef, now: datetime) -> None:
        row = await self.s.scalar(
            sa.select(Team).where(Team.provider == provider, Team.external_id == team.external_id)
        )
        if row is None:
            self.s.add(
                Team(
                    provider=provider,
                    external_id=team.external_id,
                    sport=sport,
                    original_name=team.name,
                    short_name=team.short_name,
                    tla=team.tla,
                    aliases=[],
                    updated_at=now,
                )
            )
        else:
            row.original_name, row.short_name, row.tla = team.name, team.short_name, team.tla
            row.updated_at = now

    async def upsert_match(
        self, data: MatchData, competition: str | None, now: datetime
    ) -> tuple[Match, bool]:
        """Store the provider's view; True when this run is the first to see it finished."""
        await self._team(data.provider, data.sport, data.home, now)
        await self._team(data.provider, data.sport, data.away, now)
        row = await self.s.scalar(
            sa.select(Match).where(
                Match.provider == data.provider, Match.external_id == data.external_id
            )
        )
        if row is None:
            row = Match(
                provider=data.provider,
                external_id=data.external_id,
                sport=data.sport,
                sources=[data.provider],
            )
            self.s.add(row)
        newly_finished = data.status == FINISHED and row.finished_seen_at is None
        row.competition_code = data.competition_code
        row.competition = competition
        row.season = data.season
        row.matchday = data.matchday
        row.stage = data.stage[:32]
        row.home_team_id, row.away_team_id = data.home.external_id, data.away.external_id
        row.home_name, row.away_name = data.home.name, data.away.name
        row.home_short, row.away_short = data.home.short_name, data.away.short_name
        row.scheduled_at = data.scheduled_at
        row.status = data.status
        row.home_score, row.away_score = data.home_score, data.away_score
        row.winner = data.winner
        row.venue, row.referee = data.venue[:200], data.referee[:200]
        row.updated_at = now
        if newly_finished:
            row.finished_seen_at = now
        await self.s.flush()
        return row, newly_finished

    async def finished_between(self, start: datetime, end: datetime) -> list[Match]:
        stmt = (
            sa.select(Match)
            .where(
                Match.status == FINISHED,
                Match.scheduled_at >= start,
                Match.scheduled_at <= end,
                Match.home_score.is_not(None),
            )
            .order_by(Match.scheduled_at)
        )
        return list((await self.s.scalars(stmt)).all())

    async def scheduled_between(
        self, start: datetime, end: datetime, codes: Sequence[str]
    ) -> list[Match]:
        stmt = (
            sa.select(Match)
            .where(
                Match.scheduled_at >= start,
                Match.scheduled_at < end,
                Match.competition_code.in_(list(codes)),
            )
            .order_by(Match.scheduled_at)
        )
        return list((await self.s.scalars(stmt)).all())

    async def result_pending(self, since: datetime, codes: Sequence[str]) -> list[Match]:
        stmt = (
            sa.select(Match)
            .where(
                Match.status == FINISHED,
                Match.result_posted_at.is_(None),
                Match.finished_seen_at >= since,
                Match.home_score.is_not(None),
                Match.competition_code.in_(list(codes)),
            )
            .order_by(Match.scheduled_at)
        )
        return list((await self.s.scalars(stmt)).all())

    async def save_standings(
        self,
        provider: str,
        code: str,
        competition: str | None,
        rows: Sequence[StandingRow],
        now: datetime,
    ) -> None:
        row = await self.s.scalar(
            sa.select(Standing).where(
                Standing.provider == provider, Standing.competition_code == code
            )
        )
        if row is None:
            row = Standing(provider=provider, competition_code=code)
            self.s.add(row)
        row.competition = competition
        row.rows = [r.as_dict() for r in rows]
        row.fetched_at = now
        await self.s.flush()

    async def standings(self, code: str) -> Standing | None:
        return await self.s.scalar(
            sa.select(Standing).where(Standing.competition_code == code.upper())
        )

    async def all_standings(self) -> list[Standing]:
        return list((await self.s.scalars(sa.select(Standing))).all())


#: statuses that are real news for trending (not baseline, duplicates, stale or throttled)
NEWS_STATUSES = (
    ArticleStatus.AI_PENDING,
    ArticleStatus.PENDING_REVIEW,
    ArticleStatus.HELD,
    ArticleStatus.QUEUED,
    ArticleStatus.PUBLISHED,
    ArticleStatus.PREVIEWED,
    ArticleStatus.UNCERTAIN,
    ArticleStatus.MERGED,
    ArticleStatus.REJECTED,
    ArticleStatus.EXPIRED,
)


class TrendingRepo:
    """Phase 5: entity mentions and trending detections."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def mentions_since(self, since: datetime) -> list[Article]:
        stmt = sa.select(Article).where(
            Article.effective_at >= since,
            Article.status.in_([s.value for s in NEWS_STATUSES]),
            Article.event_type.is_not(None),
        )
        return list((await self.s.scalars(stmt)).all())

    async def add(self, topic: TrendingTopic) -> TrendingTopic:
        self.s.add(topic)
        await self.s.flush()
        return topic

    async def last_alert(self, key: str) -> datetime | None:
        return await self.s.scalar(
            sa.select(sa.func.max(TrendingTopic.alerted_at)).where(TrendingTopic.key == key)
        )

    async def recent(self, since: datetime, limit: int = 10) -> list[TrendingTopic]:
        stmt = (
            sa.select(TrendingTopic)
            .where(TrendingTopic.detected_at >= since)
            .order_by(TrendingTopic.detected_at.desc(), TrendingTopic.ratio.desc())
            .limit(limit * 4)
        )
        seen: set[str] = set()
        out: list[TrendingTopic] = []
        for row in (await self.s.scalars(stmt)).all():
            if row.key not in seen:
                seen.add(row.key)
                out.append(row)
        return out[:limit]


class Repositories:
    """One unit of work: all repositories share one session (one transaction until commit)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = SettingsRepo(session)
        self.locks = LockRepo(session)
        self.sports = SportRepo(session)
        self.sources = SourceRepo(session)
        self.channels = ChannelRepo(session)
        self.articles = ArticleRepo(session)
        self.posts = PostRepo(session)
        self.jobs = JobRepo(session)
        self.logs = LogRepo(session)
        self.ai_runs = AIRunRepo(session)
        self.summaries = SummaryRepo(session)
        self.reviews = ReviewRepo(session)
        self.glossary = GlossaryRepo(session)
        self.updates = UpdateRepo(session)
        self.stories = StoryRepo(session)
        self.claims = ClaimRepo(session)
        self.intel = IntelRepo(session)
        self.sports_data = SportsDataRepo(session)
        self.trending = TrendingRepo(session)

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
