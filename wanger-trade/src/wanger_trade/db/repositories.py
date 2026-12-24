"""All SQL lives here (ORM / parameterized statements only — never string-built SQL)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_trade.config.models import GlossaryEntry, MarketsFile, SourceConfig
from wanger_trade.db.tables import (
    AIRun,
    Article,
    Asset,
    CalendarEventRow,
    Channel,
    Claim,
    Evidence,
    Market,
    NameGlossary,
    ProcessingJob,
    PublishedPost,
    ReviewRequest,
    Setting,
    Source,
    SourceHealth,
    StoryCluster,
    Summary,
    SystemLog,
    TelegramUpdate,
    TrendingTopic,
)
from wanger_trade.domain.article import ArticleDraft
from wanger_trade.domain.calendar import CalendarEvent
from wanger_trade.domain.enums import (
    ArticleStatus,
    ChannelRole,
    DedupLevel,
    JobStatus,
    PostStatus,
    Stage,
)
from wanger_trade.domain.text import normalize_for_match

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
    digest = hashlib.blake2b(f"wanger_trade:{name}".encode(), digest_size=8).digest()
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


class MarketRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, markets: MarketsFile, now: datetime) -> int:
        """Mirror config/markets.yaml (a market or asset removed from the file stays, inactive)."""
        for market in markets.markets:
            values: dict[str, Any] = {
                "name_en": market.name_en,
                "name_fa": market.name_fa,
                "hashtag": market.hashtag,
                "icon": market.icon,
                "active": market.active,
                "weight": market.weight,
                "updated_at": now,
            }
            stmt = _insert(self.s, Market).values(id=market.id, created_at=now, **values)
            await self.s.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=values))
        for asset in markets.assets:
            values = {
                "market": asset.market,
                "name_en": asset.name_en,
                "name_fa": asset.name_fa,
                "hashtag": asset.hashtag,
                "ambiguous": asset.ambiguous,
                "active": True,
                "updated_at": now,
            }
            stmt = _insert(self.s, Asset).values(symbol=asset.symbol, created_at=now, **values)
            await self.s.execute(stmt.on_conflict_do_update(index_elements=["symbol"], set_=values))
        ids = [m.id for m in markets.markets]
        symbols = [a.symbol for a in markets.assets]
        await self.s.execute(
            sa.update(Market).where(Market.id.not_in(ids)).values(active=False, updated_at=now)
        )
        await self.s.execute(
            sa.update(Asset)
            .where(Asset.symbol.not_in(symbols))
            .values(active=False, updated_at=now)
        )
        return len(ids)

    async def all(self) -> list[Market]:
        return list((await self.s.scalars(sa.select(Market).order_by(Market.id))).all())


class SourceRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, configs: Sequence[SourceConfig], now: datetime) -> int:
        """Mirror config/sources.yaml (the seed file) into ``sources``.

        A source removed from the file stays in the table, inactive (its articles keep their
        reference). ``reliability_score`` comes from the file only: a human decides it.
        """
        for cfg in configs:
            data = cfg.model_dump(mode="json")
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            values = {
                "name": cfg.name,
                "domain": cfg.domain,
                "country": cfg.country,
                "language": cfg.language,
                "market": cfg.market,
                "owner_group": cfg.owner_group,
                "source_type": cfg.source_type.value,
                "transport": cfg.transport.value,
                "reliability_score": cfg.reliability_score,
                "active": cfg.active,
                "inactive_reason": cfg.inactive_reason,
                "rss_url": cfg.rss_url,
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


class ChannelRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def ensure(
        self, chat_key: str, role: ChannelRole, name: str, now: datetime, language: str = "fa"
    ) -> Channel:
        """The channel row for a chat (created on first use; role/name follow the env)."""
        stmt = _insert(self.s, Channel).values(
            telegram_chat_id=chat_key,
            name=name,
            role=role.value,
            active=True,
            language=language,
            created_at=now,
            updated_at=now,
        )
        await self.s.execute(
            stmt.on_conflict_do_update(
                index_elements=["telegram_chat_id"],
                set_={
                    "role": role.value,
                    "name": name,
                    "language": language,
                    "updated_at": now,
                },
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


@dataclass(frozen=True, slots=True)
class NearCandidate:
    article_id: int
    simhash: int | None
    token_count: int
    title_key: str
    original_id: int
    effective_at: datetime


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
        self,
        url_key: str,
        content_hash: str | None,
        min_tokens: int,
        token_count: int,
        around: datetime,
        window: timedelta,
    ) -> tuple[Article, str] | None:
        """Level 1: the oldest article with the same URL key, else the same content hash.

        The same text counts only within ``window`` of the item's own time: central banks reuse
        one headline for every decision ("Federal Reserve issues FOMC statement")."""
        found = await self.s.scalar(
            sa.select(Article).where(Article.url_key == url_key).order_by(Article.id).limit(1)
        )
        if found is not None:
            return found, "url"
        if content_hash and token_count >= min_tokens:
            found = await self.s.scalar(
                sa.select(Article)
                .where(
                    Article.hash == content_hash,
                    Article.effective_at.between(around - window, around + window),
                )
                .order_by(Article.id)
                .limit(1)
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
                Article.effective_at,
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
                effective_at=r[5],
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

    async def count_new_since(self, source_id: str, since: datetime) -> int:
        """Items counted against the source's hourly burst limit."""
        counted = [
            ArticleStatus.NEW,
            ArticleStatus.AI_PENDING,
            ArticleStatus.PENDING_REVIEW,
            ArticleStatus.HELD,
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
        """New items since then by market | source | event, the most first. What the first read of
        a feed stored (``baseline``) is not news."""
        col = {"market": Article.market, "source": Article.source_id, "event": Article.event_type}[
            column
        ]
        count = sa.func.count()
        stmt = (
            sa.select(col, count)
            .where(
                Article.fetched_at >= since,
                Article.status != ArticleStatus.BASELINE.value,
                col.is_not(None),
            )
            .group_by(col)
            .order_by(count.desc(), col)
        )
        return {str(k): int(n) for k, n in (await self.s.execute(stmt)).all()}

    async def forget_texts(self, before: datetime) -> int:
        """Empty the feed bodies of old items; headline, link and summary stay."""
        stmt = (
            sa.update(Article)
            .where(Article.fetched_at < before, Article.content_original != "")
            .values(content_original="")
            .returning(Article.id)
        )
        return len((await self.s.execute(stmt)).all())

    async def human_decisions(self, since: datetime) -> dict[str, tuple[int, int]]:
        """Per source: how many of its items a human approved and how many a human rejected."""
        approved = sa.func.sum(sa.case((Article.approved_by.is_not(None), 1), else_=0))
        by_human = Article.review_reason.startswith("rejected by ")
        rejected = sa.func.sum(
            sa.case((sa.and_(Article.status == ArticleStatus.REJECTED.value, by_human), 1), else_=0)
        )
        stmt = (
            sa.select(Article.source_id, approved, rejected)
            .where(Article.fetched_at >= since)
            .group_by(Article.source_id)
        )
        return {sid: (int(a), int(r)) for sid, a, r in (await self.s.execute(stmt)).all()}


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

    async def claim(
        self,
        *,
        channel_id: int,
        run_id: str,
        now: datetime,
        max_attempts: int,
        article_id: int | None = None,
        key: str | None = None,
    ) -> PublishedPost | None:
        """Atomically take the right to send. None → someone else holds it, or it is done.
        ``key``: a post without an article of its own (the calendar, an extra channel)."""
        if key is None:
            if article_id is None:
                raise ValueError("a post needs an article or a key")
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

    async def recent_of_channel(
        self, channel_id: int, status: PostStatus, since: datetime
    ) -> list[int]:
        """The articles a channel got since then, oldest first."""
        stmt = (
            sa.select(PublishedPost.article_id)
            .where(
                PublishedPost.channel_id == channel_id,
                PublishedPost.article_id.is_not(None),
                PublishedPost.status == status.value,
                PublishedPost.updated_at >= since,
            )
            .order_by(PublishedPost.id)
        )
        return [int(i) for i in (await self.s.scalars(stmt)).all() if i is not None]

    async def sent_articles(
        self,
        channel_id: int,
        since: datetime,
        until: datetime,
        status: PostStatus = PostStatus.SENT,
    ) -> list[tuple[PublishedPost, Article]]:
        """The news posts of a channel in [since, until), in the order they were sent."""
        at = sa.func.coalesce(PublishedPost.sent_at, PublishedPost.updated_at)
        stmt = (
            sa.select(PublishedPost, Article)
            .join(Article, Article.id == PublishedPost.article_id)
            .where(
                PublishedPost.channel_id == channel_id,
                PublishedPost.status == status.value,
                at >= since,
                at < until,
            )
            .order_by(at, PublishedPost.id)
        )
        return [(p, a) for p, a in (await self.s.execute(stmt)).all()]

    async def sent_count(self, since: datetime) -> tuple[int, int]:
        """Sent since then: (news in the main target, all other posts)."""
        other = PublishedPost.article_id.is_(None)
        stmt = (
            sa.select(other, sa.func.count())
            .where(PublishedPost.status == PostStatus.SENT.value, PublishedPost.sent_at >= since)
            .group_by(other)
        )
        found = {bool(is_other): int(n) for is_other, n in (await self.s.execute(stmt)).all()}
        return found.get(False, 0), found.get(True, 0)

    async def by_keys(self, keys: Sequence[str]) -> dict[str, PublishedPost]:
        if not keys:
            return {}
        stmt = sa.select(PublishedPost).where(PublishedPost.idempotency_key.in_(keys))
        return {p.idempotency_key: p for p in (await self.s.scalars(stmt)).all()}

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

    async def purge(self, before: datetime) -> int:
        stmt = sa.delete(SystemLog).where(SystemLog.created_at < before).returning(SystemLog.id)
        return len((await self.s.execute(stmt)).all())


# ------------------------------------------------------------------------------ Phase 2


@dataclass(frozen=True, slots=True)
class AIUsageRow:
    operation: str
    calls: int
    failed: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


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

    async def usage(self, since: datetime) -> list[AIUsageRow]:
        """Calls, failures, tokens and the estimated cost per operation."""
        failed = sa.func.sum(sa.case((AIRun.status != "ok", 1), else_=0))
        stmt = (
            sa.select(
                AIRun.operation,
                sa.func.count(),
                failed,
                sa.func.sum(AIRun.input_tokens),
                sa.func.sum(AIRun.output_tokens + AIRun.thinking_tokens),
                sa.func.sum(AIRun.cost_usd),
            )
            .where(AIRun.started_at >= since, AIRun.status != "skipped")
            .group_by(AIRun.operation)
            .order_by(AIRun.operation)
        )
        return [
            AIUsageRow(str(op), int(n), int(bad), int(tokens), int(out), float(cost))
            for op, n, bad, tokens, out, cost in (await self.s.execute(stmt)).all()
        ]

    async def forget_texts(self, before: datetime) -> int:
        """Drop the raw answers of old calls; their counts and costs stay."""
        stmt = (
            sa.update(AIRun)
            .where(AIRun.started_at < before, AIRun.response_excerpt.is_not(None))
            .values(response_excerpt=None)
            .returning(AIRun.id)
        )
        return len((await self.s.execute(stmt)).all())

    async def recent(self, limit: int = 20) -> list[AIRun]:
        stmt = sa.select(AIRun).order_by(AIRun.id.desc()).limit(limit)
        return list((await self.s.scalars(stmt)).all())


class SummaryRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, summary: Summary) -> Summary:
        self.s.add(summary)
        await self.s.flush()
        return summary

    async def get(self, summary_id: int | None) -> Summary | None:
        return None if summary_id is None else await self.s.get(Summary, summary_id)

    async def cached(self, source_hash: str, prompt_version: str) -> Summary | None:
        """A valid AI summary of exactly the same source text and prompt (no second call)."""
        return await self.s.scalar(
            sa.select(Summary)
            .where(
                Summary.source_hash == source_hash,
                Summary.prompt_version == prompt_version,
                Summary.valid.is_(True),
                Summary.origin.not_in(("human", "translation")),
            )
            .order_by(Summary.id.desc())
            .limit(1)
        )

    async def translation(self, article_id: int, language: str, source_hash: str) -> Summary | None:
        """The stored translation of exactly this Persian text, accepted or refused."""
        return await self.s.scalar(
            sa.select(Summary)
            .where(
                Summary.article_id == article_id,
                Summary.language == language,
                Summary.origin == "translation",
                Summary.source_hash == source_hash,
            )
            .order_by(Summary.id.desc())
            .limit(1)
        )

    async def refused_translations(self, limit: int) -> list[Summary]:
        stmt = (
            sa.select(Summary)
            .where(Summary.origin == "translation", Summary.valid.is_(False))
            .order_by(Summary.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class CalendarRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def replace(
        self, source_id: str, events: Sequence[CalendarEvent], first: date, now: datetime
    ) -> None:
        """The events of one source from ``first`` on: a moved or cancelled one disappears."""
        await self.s.execute(
            sa.delete(CalendarEventRow).where(
                CalendarEventRow.source_id == source_id, CalendarEventRow.day >= first
            )
        )
        for event in events:
            if event.day >= first:
                self.s.add(
                    CalendarEventRow(
                        source_id=source_id,
                        title=event.title,
                        name_fa=event.name_fa,
                        country=event.country,
                        day=event.day,
                        starts_at=event.starts_at,
                        important=event.important,
                        read_at=now,
                    )
                )
        await self.s.flush()

    async def purge(self, sources: Sequence[str], before: date) -> None:
        """Past events, and those of a source that is no longer in the file."""
        await self.s.execute(
            sa.delete(CalendarEventRow).where(
                sa.or_(CalendarEventRow.day < before, CalendarEventRow.source_id.not_in(sources))
            )
        )

    async def between(self, first: date, last: date) -> list[CalendarEvent]:
        stmt = sa.select(CalendarEventRow).where(CalendarEventRow.day.between(first, last))
        return [
            CalendarEvent(
                r.source_id, r.title, r.name_fa, r.country, r.day, r.starts_at, r.important
            )
            for r in (await self.s.scalars(stmt)).all()
        ]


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

    async def open_card_articles(self) -> list[Article]:
        """Items with a card that still has its buttons."""
        stmt = (
            sa.select(Article)
            .where(
                Article.id.in_(
                    sa.select(ReviewRequest.article_id).where(
                        ReviewRequest.kind == "card", ReviewRequest.status == "open"
                    )
                )
            )
            .order_by(Article.id)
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
    """``name_glossary``. The config file's entries are synced in as origin=config;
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
                    row.kind, row.updated_at = entry.kind, now
        await self.s.flush()
        return len(entries)

    async def propose(
        self,
        *,
        key: str,
        original: str,
        fa: str,
        kind: str,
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

    async def purge(self, before: datetime) -> int:
        """Forget old updates that were handled (the offset is Telegram's own)."""
        stmt = (
            sa.delete(TelegramUpdate)
            .where(TelegramUpdate.processed_at < before)
            .returning(TelegramUpdate.update_id)
        )
        return len((await self.s.execute(stmt)).all())

    async def mark(self, row: TelegramUpdate, outcome: str, now: datetime) -> None:
        row.processed_at = now
        row.outcome = outcome[:64]
        await self.s.flush()


class StoryRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, story: StoryCluster) -> StoryCluster:
        self.s.add(story)
        await self.s.flush()
        return story

    async def get(self, story_id: int | None) -> StoryCluster | None:
        return None if story_id is None else await self.s.get(StoryCluster, story_id)

    async def recent(self, since: datetime, limit: int) -> list[StoryCluster]:
        stmt = (
            sa.select(StoryCluster)
            .where(StoryCluster.last_updated >= since)
            .order_by(StoryCluster.last_updated.desc(), StoryCluster.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def sent_message(self, article_ids: Sequence[int], channel_id: int) -> int | None:
        """The first message of the earliest sent post among these reports, in this channel."""
        posts = await self.s.scalars(
            sa.select(PublishedPost)
            .where(
                PublishedPost.article_id.in_(list(article_ids)),
                PublishedPost.channel_id == channel_id,
                PublishedPost.status == PostStatus.SENT.value,
            )
            .order_by(PublishedPost.sent_at, PublishedPost.id)
        )
        return next((int(p.message_ids[0]) for p in posts.all() if p.message_ids), None)


class ClaimRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, claim: Claim) -> Claim:
        self.s.add(claim)
        await self.s.flush()
        return claim

    async def for_story(self, story_id: int) -> list[Claim]:
        stmt = sa.select(Claim).where(Claim.story_id == story_id).order_by(Claim.id)
        return list((await self.s.scalars(stmt)).all())

    async def forget(self, story_id: int, article_id: int) -> None:
        """Drop the claims of an earlier draft of this report."""
        mine = sa.select(Claim.id).where(Claim.story_id == story_id, Claim.article_id == article_id)
        await self.s.execute(sa.delete(Evidence).where(Evidence.claim_id.in_(mine)))
        await self.s.execute(
            sa.delete(Claim).where(Claim.story_id == story_id, Claim.article_id == article_id)
        )

    async def add_evidence(self, evidence: Evidence) -> bool:
        """False when this report already spoke about this claim."""
        values = {
            c.name: getattr(evidence, c.name) for c in Evidence.__table__.columns if c.name != "id"
        }
        stmt = (
            _insert(self.s, Evidence)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(Evidence.id)
        )
        return (await self.s.execute(stmt)).first() is not None

    async def evidence(self, claim_id: int) -> list[Evidence]:
        stmt = sa.select(Evidence).where(Evidence.claim_id == claim_id).order_by(Evidence.id)
        return list((await self.s.scalars(stmt)).all())


@dataclass(frozen=True, slots=True)
class NewsRow:
    article_id: int
    at: datetime
    assets: list[str]
    story_id: int | None
    institutions: list[str]


class TrendingRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def news_since(self, since: datetime) -> list[NewsRow]:
        """The market news since then (nothing rejected, copied or from a first read). Only the
        columns a count needs: this is read often."""
        no_news = (
            ArticleStatus.BASELINE,
            ArticleStatus.STALE,
            ArticleStatus.REJECTED,
            ArticleStatus.DUPLICATE,
        )
        stmt = (
            sa.select(
                Article.id,
                Article.effective_at,
                Article.assets,
                Article.story_id,
                StoryCluster.topic,
            )
            .outerjoin(StoryCluster, StoryCluster.id == Article.story_id)
            .where(
                Article.effective_at >= since,
                Article.status.not_in([s.value for s in no_news]),
            )
        )
        return [
            NewsRow(id_, at, assets or [], story_id, (topic or {}).get("institutions") or [])
            for id_, at, assets, story_id, topic in (await self.s.execute(stmt)).all()
        ]

    async def add(self, topic: TrendingTopic) -> None:
        self.s.add(topic)
        await self.s.flush()

    async def recent(self, since: datetime) -> list[TrendingTopic]:
        stmt = (
            sa.select(TrendingTopic)
            .where(TrendingTopic.detected_at >= since)
            .order_by(TrendingTopic.detected_at.desc(), TrendingTopic.id.desc())
        )
        return list((await self.s.scalars(stmt)).all())


class Repositories:
    """One unit of work: all repositories share one session (one transaction until commit)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = SettingsRepo(session)
        self.locks = LockRepo(session)
        self.markets = MarketRepo(session)
        self.sources = SourceRepo(session)
        self.channels = ChannelRepo(session)
        self.articles = ArticleRepo(session)
        self.posts = PostRepo(session)
        self.jobs = JobRepo(session)
        self.logs = LogRepo(session)
        self.ai_runs = AIRunRepo(session)
        self.summaries = SummaryRepo(session)
        self.calendar = CalendarRepo(session)
        self.reviews = ReviewRepo(session)
        self.glossary = GlossaryRepo(session)
        self.updates = UpdateRepo(session)
        self.stories = StoryRepo(session)
        self.claims = ClaimRepo(session)
        self.trending = TrendingRepo(session)

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
