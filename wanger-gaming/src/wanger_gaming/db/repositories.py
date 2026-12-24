"""All SQL lives here (ORM / parameterized statements only — never string-built SQL)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_gaming.config.models import GlossaryEntry, SourceConfig
from wanger_gaming.db.tables import (
    AIRun,
    Article,
    BaseTextRow,
    CalendarRow,
    Channel,
    ClaimEvidence,
    Delivery,
    NameGlossary,
    OfferRow,
    ProcessingJob,
    PublishedPost,
    ReleaseStatement,
    ReviewRequest,
    Setting,
    Source,
    SourceHealth,
    Story,
    StoryClaim,
    SystemLog,
    TelegramUpdate,
    Translation,
)
from wanger_gaming.domain.article import ArticleDraft
from wanger_gaming.domain.enums import (
    OPEN_DELIVERIES,
    ArticleStatus,
    ChannelRole,
    DedupLevel,
    DeliveryStatus,
    JobStatus,
    PostStatus,
    Stage,
)
from wanger_gaming.domain.gaming import GamingClassification
from wanger_gaming.domain.offers import Offer
from wanger_gaming.domain.text import normalize_for_match

LOCK_PREFIX = "lock:"
#: ``published_posts.language`` of a post that carries the source's own title (no translation)
ORIGINAL_LANGUAGE = "orig"


@dataclass(frozen=True, slots=True)
class MentionRow:
    id: int
    at: datetime
    story_id: int | None
    franchises: list[str]
    publishers: list[str]
    game: str | None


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
    digest = hashlib.blake2b(f"wanger_gaming:{name}".encode(), digest_size=8).digest()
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
                "scope": cfg.scope.value,
                "owner_group": cfg.owner_group,
                "source_type": cfg.source_type.value,
                "transport": cfg.transport.value,
                "reliability_score": cfg.reliability_score,
                "active": cfg.active,
                "inactive_reason": cfg.inactive_reason,
                "rss_url": cfg.rss_url,
                "api_config": cfg.api_config.model_dump() if cfg.api_config else None,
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
        self,
        chat_key: str,
        role: ChannelRole,
        name: str,
        now: datetime,
        language: str | None = None,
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


class ArticleRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, article_id: int) -> Article | None:
        return await self.s.get(Article, article_id)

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
        self,
        draft: ArticleDraft,
        status: ArticleStatus,
        now: datetime,
        *,
        reason: str | None,
        classification: GamingClassification,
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
            platforms=classification.platforms,
            publishers=classification.publishers,
            franchises=classification.franchises,
            event_type=classification.event_type.value,
            classification=classification.explain(),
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

    async def empty_texts_before(self, before: datetime) -> None:
        """Never deletes a row: its keys stop an old feed item from looking new again."""
        await self.s.execute(
            sa.update(Article)
            .where(
                Article.fetched_at < before,
                sa.or_(Article.content_original != "", Article.description_original != ""),
            )
            .values(content_original="", description_original="")
        )

    async def count_new_since(self, source_id: str, since: datetime) -> int:
        """Items counted against the source's hourly burst limit."""
        counted = [
            ArticleStatus.NEW,
            ArticleStatus.AI_PENDING,
            ArticleStatus.PENDING_REVIEW,
            ArticleStatus.QUEUED,
            ArticleStatus.PUBLISHED,
            ArticleStatus.PREVIEWED,
            ArticleStatus.MERGED,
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

    async def waiting(self, statuses: Sequence[ArticleStatus], limit: int) -> list[Article]:
        """The most important first."""
        stmt = (
            sa.select(Article)
            .where(Article.status.in_([s.value for s in statuses]))
            .order_by(sa.func.coalesce(Article.importance_score, 0).desc(), Article.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def without_base_text(
        self, status: ArticleStatus, since: datetime, limit: int
    ) -> list[Article]:
        stmt = (
            sa.select(Article)
            .where(
                Article.status == status.value,
                Article.base_text_id.is_(None),
                Article.effective_at >= since,
            )
            .order_by(Article.id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def about(self, words: str, franchises: Sequence[str], limit: int) -> list[Article]:
        """News that names a game: its series id, or the words in a title or a base text."""
        pattern = f"%{_like(words)}%"
        named = sa.select(BaseTextRow.article_id).where(
            sa.or_(
                BaseTextRow.game.ilike(pattern, escape="\\"),
                BaseTextRow.title.ilike(pattern, escape="\\"),
            )
        )
        found = [Article.title_original.ilike(pattern, escape="\\"), Article.id.in_(named)]
        found += [
            sa.cast(Article.franchises, sa.Text).like(f'%"{_like(f)}"%', escape="\\")
            for f in franchises
        ]
        hidden = [ArticleStatus.DUPLICATE, ArticleStatus.IRRELEVANT, ArticleStatus.FILTERED]
        stmt = (
            sa.select(Article)
            .where(sa.or_(*found), Article.status.not_in([s.value for s in hidden]))
            .order_by(Article.effective_at.desc(), Article.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def chosen(self, event: str, since: datetime) -> int:
        """Items of a kind that went (or will go) out."""
        stmt = sa.select(sa.func.count()).where(
            Article.event_type == event,
            Article.fetched_at >= since,
            Article.status.in_([ArticleStatus.QUEUED.value, ArticleStatus.PUBLISHED.value]),
        )
        return int(await self.s.scalar(stmt) or 0)

    async def breaking_since(self, since: datetime) -> list[datetime]:
        stmt = sa.select(Article.breaking_at).where(Article.breaking_at >= since)
        return [at for at in (await self.s.scalars(stmt)).all() if at is not None]

    async def decisions(self, since: datetime) -> dict[str, int]:
        """Items a human approved or rejected."""
        approved = sa.select(sa.func.count()).where(Article.approved_at >= since)
        rejected = sa.select(sa.func.count()).where(
            Article.status == ArticleStatus.REJECTED.value, Article.updated_at >= since
        )
        found = {
            "approve": int(await self.s.scalar(approved) or 0),
            "reject": int(await self.s.scalar(rejected) or 0),
        }
        return {k: n for k, n in found.items() if n}

    async def mentions(self, since: datetime) -> list[MentionRow]:
        """What every real news item since then was about."""
        left_out = [
            s.value
            for s in (
                ArticleStatus.BASELINE,
                ArticleStatus.STALE,
                ArticleStatus.DUPLICATE,
                ArticleStatus.FILTERED,
                ArticleStatus.IRRELEVANT,
            )
        ]
        stmt = (
            sa.select(
                Article.id,
                Article.effective_at,
                Article.story_id,
                Article.franchises,
                Article.publishers,
                BaseTextRow.game,
            )
            .outerjoin(BaseTextRow, BaseTextRow.id == Article.base_text_id)
            .where(Article.effective_at >= since, Article.status.not_in(left_out))
        )
        return [
            MentionRow(i, at, story, list(series or []), list(publishers or []), game)
            for i, at, story, series, publishers, game in (await self.s.execute(stmt)).all()
        ]

    async def counts_by(self, column: str, since: datetime) -> dict[str, int]:
        field = {"source": Article.source_id, "event": Article.event_type}[column]
        stmt = (
            sa.select(field, sa.func.count())
            .where(Article.fetched_at >= since, Article.status != ArticleStatus.BASELINE.value)
            .group_by(field)
            .order_by(sa.func.count().desc())
        )
        return {str(k): int(n) for k, n in (await self.s.execute(stmt)).all()}

    async def status_counts(self, since: datetime | None = None) -> dict[str, int]:
        stmt = sa.select(Article.status, sa.func.count()).group_by(Article.status)
        if since is not None:
            stmt = stmt.where(Article.fetched_at >= since)
        return {status: int(count) for status, count in (await self.s.execute(stmt)).all()}


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def idempotency_key(article_id: int, channel_id: int, language: str) -> str:
    return f"article:{article_id}:channel:{channel_id}:lang:{language}"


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
        article_id: int | None,
        channel_id: int,
        language: str,
        run_id: str,
        now: datetime,
        max_attempts: int,
        key: str | None = None,
    ) -> PublishedPost | None:
        """Atomically take the right to send. None → someone else holds it, or it is done.
        ``key``: a post that belongs to no single article (a digest)."""
        if key is None:
            assert article_id is not None
            key = idempotency_key(article_id, channel_id, language)
        stmt = (
            _insert(self.s, PublishedPost)
            .values(
                idempotency_key=key,
                article_id=article_id,
                channel_id=channel_id,
                language=language,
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

    async def message_of(self, article_id: int, channel_id: int, language: str) -> int | None:
        """The message of an item in one channel, to reply to."""
        post = await self.get(idempotency_key(article_id, channel_id, language))
        if post is None or post.status != PostStatus.SENT.value or not post.message_ids:
            return None
        return int(post.message_ids[0])

    async def digest_items(
        self, channel_id: int, language: str, since: datetime, without: str
    ) -> list[tuple[PublishedPost, Article]]:
        """What one channel got in one language (in a dry run: the previews)."""
        stmt = (
            sa.select(PublishedPost, Article)
            .join(Article, Article.id == PublishedPost.article_id)
            .where(
                PublishedPost.channel_id == channel_id,
                PublishedPost.language == language,
                PublishedPost.status.in_([PostStatus.SENT.value, PostStatus.DRY_RUN.value]),
                PublishedPost.claimed_at >= since,
                Article.source_id != without,
            )
        )
        return [(p, a) for p, a in (await self.s.execute(stmt)).all()]

    async def delays(self, since: datetime) -> list[float]:
        """Minutes from the source's publication to each post."""
        stmt = (
            sa.select(PublishedPost.sent_at, Article.effective_at)
            .join(Article, Article.id == PublishedPost.article_id)
            .where(PublishedPost.status == PostStatus.SENT.value, PublishedPost.sent_at >= since)
        )
        rows = (await self.s.execute(stmt)).all()
        return [max(0.0, (sent - at).total_seconds() / 60) for sent, at in rows if sent]

    async def stale_claims(self, older_than: datetime) -> list[PublishedPost]:
        stmt = sa.select(PublishedPost).where(
            PublishedPost.status == PostStatus.CLAIMED.value, PublishedPost.claimed_at < older_than
        )
        return list((await self.s.scalars(stmt)).all())

    async def sent_by_language(self, since: datetime) -> dict[str, int]:
        stmt = (
            sa.select(PublishedPost.language, sa.func.count())
            .where(PublishedPost.status == PostStatus.SENT.value, PublishedPost.sent_at >= since)
            .group_by(PublishedPost.language)
        )
        return {lang: int(n) for lang, n in (await self.s.execute(stmt)).all()}

    async def empty_texts_before(self, before: datetime) -> None:
        await self.s.execute(
            sa.update(PublishedPost)
            .where(PublishedPost.created_at < before, PublishedPost.text.is_not(None))
            .values(text=None)
        )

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
        """``reset``: a finished job of the same stage is started again."""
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
        keys = ["article_id", "stage"]
        if reset:
            again = {
                "status": JobStatus.PENDING.value,
                "priority": priority,
                "attempts": 0,
                "available_at": now,
                "locked_until": None,
                "finished_at": None,
                "updated_at": now,
            }
            await self.s.execute(stmt.on_conflict_do_update(index_elements=keys, set_=again))
        else:
            await self.s.execute(stmt.on_conflict_do_nothing(index_elements=keys))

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

    async def delete_before(self, before: datetime) -> None:
        await self.s.execute(sa.delete(SystemLog).where(SystemLog.created_at < before))

    async def recent(self, limit: int = 20, levels: Sequence[str] | None = None) -> list[SystemLog]:
        stmt = sa.select(SystemLog).order_by(SystemLog.id.desc()).limit(limit)
        if levels is not None:
            stmt = stmt.where(SystemLog.level.in_(list(levels)))
        return list((await self.s.scalars(stmt)).all())


# ------------------------------------------------------------------------------ Phase 2


class TextRepo:
    """``base_texts`` and ``translations``. Rows are added, never rewritten."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add_base(self, row: BaseTextRow) -> BaseTextRow:
        self.s.add(row)
        await self.s.flush()
        return row

    async def base(self, base_text_id: int | None) -> BaseTextRow | None:
        return None if base_text_id is None else await self.s.get(BaseTextRow, base_text_id)

    async def translation(self, base_id: int, language: str, version: str) -> Translation | None:
        return await self.s.scalar(
            sa.select(Translation).where(
                Translation.base_text_id == base_id,
                Translation.language == language,
                Translation.prompt_version == version,
            )
        )

    async def approved(self, base_id: int, language: str) -> Translation | None:
        """The newest checked translation (an older prompt's stays good after an upgrade)."""
        return await self.s.scalar(
            sa.select(Translation)
            .where(
                Translation.base_text_id == base_id,
                Translation.language == language,
                Translation.status == "ok",
            )
            .order_by(Translation.id.desc())
            .limit(1)
        )

    async def add_translation(self, row: Translation) -> Translation:
        self.s.add(row)
        await self.s.flush()
        return row

    async def checked(self, since: datetime) -> dict[str, dict[str, int]]:
        """language → {"ok": n, "rejected": n}: how the translations did in the checks."""
        stmt = (
            sa.select(Translation.language, Translation.status, sa.func.count())
            .where(Translation.created_at >= since)
            .group_by(Translation.language, Translation.status)
        )
        out: dict[str, dict[str, int]] = {}
        for language, status, n in (await self.s.execute(stmt)).all():
            out.setdefault(language, {})[status] = int(n)
        return out

    async def forget_before(self, before: datetime) -> None:
        """Old translations go; a base text stays (a game's history) without its evidence."""
        await self.s.execute(sa.delete(Translation).where(Translation.created_at < before))
        await self.s.execute(
            sa.update(BaseTextRow)
            .where(BaseTextRow.created_at < before, BaseTextRow.guard.is_not(None))
            .values(draft=sa.null(), guard=sa.null())
        )


class DeliveryRepo:
    """``deliveries``: one queue per language."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def open(
        self,
        article: Article,
        languages: Iterable[str],
        now: datetime,
        priority: int,
    ) -> int:
        """Rows for the languages that have none yet. English needs no translation."""
        assert article.base_text_id is not None
        added = 0
        for language in languages:
            status = DeliveryStatus.READY if language == "en" else DeliveryStatus.TRANSLATE
            stmt = (
                _insert(self.s, Delivery)
                .values(
                    article_id=article.id,
                    language=language,
                    base_text_id=article.base_text_id,
                    status=status.value,
                    priority=priority,
                    attempts=0,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["article_id", "language"])
                .returning(Delivery.id)
            )
            if (await self.s.execute(stmt)).first() is not None:
                added += 1
        return added

    async def of(self, article_id: int) -> list[Delivery]:
        stmt = (
            sa.select(Delivery)
            .where(Delivery.article_id == article_id)
            .order_by(Delivery.id)
            .execution_options(populate_existing=True)
        )
        return list((await self.s.scalars(stmt)).all())

    async def prioritize(self, article_id: int, priority: int) -> None:
        await self.s.execute(
            sa.update(Delivery)
            .where(
                Delivery.article_id == article_id,
                Delivery.status.in_([s.value for s in OPEN_DELIVERIES]),
            )
            .values(priority=priority)
        )

    async def withdraw(self, article_id: int) -> bool:
        """Take the item out of every queue; False when a language already has it (or may)."""
        rows = await self.of(article_id)
        done = {DeliveryStatus.SENT, DeliveryStatus.UNCERTAIN, DeliveryStatus.PREVIEWED}
        if any(row.status in done for row in rows):
            return False
        await self.s.execute(sa.delete(Delivery).where(Delivery.article_id == article_id))
        return True

    async def due(
        self, status: DeliveryStatus, languages: Sequence[str], now: datetime, limit: int
    ) -> list[tuple[Delivery, Article]]:
        """Open rows of approved items, the most important first."""
        stmt = (
            sa.select(Delivery, Article)
            .join(Article, Article.id == Delivery.article_id)
            .where(
                Delivery.status == status.value,
                Delivery.language.in_(list(languages)),
                Delivery.available_at <= now,
                Article.status == ArticleStatus.QUEUED.value,
                Article.base_text_id == Delivery.base_text_id,
            )
            .order_by(Delivery.priority.desc(), Delivery.article_id.asc(), Delivery.id.asc())
            .limit(limit)
        )
        return [(row[0], row[1]) for row in (await self.s.execute(stmt)).all()]

    async def set(
        self,
        row: Delivery,
        status: DeliveryStatus,
        now: datetime,
        reason: str | None = None,
        *,
        retry_at: datetime | None = None,
    ) -> None:
        row.status = status.value
        row.reason = reason[:300] if reason else None
        row.updated_at = now
        if retry_at is not None:
            row.available_at = retry_at
        await self.s.flush()

    async def outdated(self, before: datetime) -> list[tuple[Delivery, Article]]:
        """Open rows of news older than ``before``, whatever their language."""
        stmt = (
            sa.select(Delivery, Article)
            .join(Article, Article.id == Delivery.article_id)
            .where(
                Delivery.status.in_([s.value for s in OPEN_DELIVERIES]),
                Article.effective_at < before,
            )
            .limit(1000)
        )
        return [(row[0], row[1]) for row in (await self.s.execute(stmt)).all()]

    async def counts(self, since: datetime) -> dict[str, dict[str, int]]:
        """language → status → rows (open ones, and finished ones since ``since``)."""
        stmt = (
            sa.select(Delivery.language, Delivery.status, sa.func.count())
            .where(
                sa.or_(
                    Delivery.status.in_([s.value for s in OPEN_DELIVERIES]),
                    Delivery.updated_at >= since,
                )
            )
            .group_by(Delivery.language, Delivery.status)
        )
        out: dict[str, dict[str, int]] = {}
        for language, status, n in (await self.s.execute(stmt)).all():
            out.setdefault(language, {})[status] = int(n)
        return out

    async def last_rejections(self, since: datetime) -> dict[str, str]:
        stmt = (
            sa.select(Delivery.language, Delivery.reason)
            .where(Delivery.status == DeliveryStatus.REJECTED.value, Delivery.updated_at >= since)
            .order_by(Delivery.updated_at.asc(), Delivery.id.asc())
        )
        return {lang: str(reason or "") for lang, reason in (await self.s.execute(stmt)).all()}


class GlossaryRepo:
    """``name_glossary``: the file's entries are mirrored in; only a human verifies."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def verified(self) -> list[NameGlossary]:
        stmt = sa.select(NameGlossary).where(NameGlossary.verified.is_(True))
        return list((await self.s.scalars(stmt)).all())

    async def unverified(self, limit: int) -> list[NameGlossary]:
        stmt = (
            sa.select(NameGlossary)
            .where(NameGlossary.verified.is_(False))
            .order_by(NameGlossary.name, NameGlossary.language)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def get(self, entry_id: int) -> NameGlossary | None:
        return await self.s.get(NameGlossary, entry_id)

    async def sync(self, entries: Sequence[GlossaryEntry], now: datetime) -> None:
        """The file wins for its own rows; what an admin decided in the bot stays."""
        rows = {
            (r.key, r.language): r for r in (await self.s.scalars(sa.select(NameGlossary))).all()
        }
        for entry in entries:
            key = normalize_for_match(entry.name)
            for language, local in entry.local.items():
                row = rows.get((key, language))
                if row is None:
                    self.s.add(
                        NameGlossary(
                            key=key,
                            name=entry.name,
                            kind=entry.kind,
                            aliases=list(entry.aliases),
                            language=language,
                            local_name=local,
                            verified=entry.verified,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                elif row.verified_by is None and (row.local_name, row.verified, row.aliases) != (
                    local,
                    entry.verified,
                    list(entry.aliases),
                ):
                    row.local_name, row.verified = local, entry.verified
                    row.aliases, row.updated_at = list(entry.aliases), now
        await self.s.flush()

    async def verify(
        self, row: NameGlossary, admin_id: int, now: datetime, local: str | None = None
    ) -> None:
        if local:
            row.local_name = local[:200]
        row.verified, row.verified_by, row.updated_at = True, admin_id, now
        await self.s.flush()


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

    async def add(self, run: AIRun) -> None:
        self.s.add(run)
        await self.s.flush()

    async def count_since(self, since: datetime) -> int:
        """Every request counts against the provider's quota, a failed one too."""
        stmt = sa.select(sa.func.count()).select_from(AIRun).where(AIRun.started_at >= since)
        return int(await self.s.scalar(stmt) or 0)

    async def usage(self, since: datetime) -> list[AIUsageRow]:
        stmt = (
            sa.select(
                AIRun.operation,
                sa.func.count(),
                sa.func.sum(sa.case((AIRun.status != "ok", 1), else_=0)),
                sa.func.coalesce(sa.func.sum(AIRun.input_tokens), 0),
                sa.func.coalesce(sa.func.sum(AIRun.output_tokens + AIRun.thinking_tokens), 0),
                sa.func.coalesce(sa.func.sum(AIRun.cost_usd), 0.0),
            )
            .where(AIRun.started_at >= since)
            .group_by(AIRun.operation)
            .order_by(AIRun.operation)
        )
        return [
            AIUsageRow(str(op), int(n), int(bad or 0), int(i), int(o), float(c))
            for op, n, bad, i, o, c in (await self.s.execute(stmt)).all()
        ]

    async def delete_before(self, before: datetime) -> None:
        await self.s.execute(sa.delete(AIRun).where(AIRun.started_at < before))


class ReviewRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, request: ReviewRequest) -> None:
        self.s.add(request)
        await self.s.flush()

    async def needing_cards(self, limit: int) -> list[Article]:
        """Items waiting for a human without an open card or edit, most important first."""
        has_card = (
            sa.select(ReviewRequest.id)
            .where(ReviewRequest.article_id == Article.id, ReviewRequest.status == "open")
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

    async def open_for_status(self, status: ArticleStatus) -> list[int]:
        """Articles with an open card although they no longer wait for anyone."""
        stmt = (
            sa.select(ReviewRequest.article_id)
            .join(Article, Article.id == ReviewRequest.article_id)
            .where(ReviewRequest.status == "open", Article.status == status.value)
            .distinct()
        )
        return [int(i) for i in (await self.s.scalars(stmt)).all()]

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
        request.status, request.outcome = "closed", outcome[:32]
        request.closed_at, request.closed_by = now, by
        await self.s.flush()


class UpdateRepo:
    """``telegram_updates``: the inbox of getUpdates (stored before the offset moves)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def store(
        self, update_id: int, kind: str, payload: dict[str, Any], now: datetime
    ) -> bool:
        stmt = (
            _insert(self.s, TelegramUpdate)
            .values(update_id=update_id, kind=kind, payload=payload, received_at=now)
            .on_conflict_do_nothing()
            .returning(TelegramUpdate.update_id)
        )
        return (await self.s.execute(stmt)).first() is not None

    async def pending(self, limit: int = 500) -> list[TelegramUpdate]:
        stmt = (
            sa.select(TelegramUpdate)
            .where(TelegramUpdate.processed_at.is_(None))
            .order_by(TelegramUpdate.update_id.asc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def mark(self, update_id: int, outcome: str, now: datetime) -> None:
        await self.s.execute(
            sa.update(TelegramUpdate)
            .where(TelegramUpdate.update_id == update_id)
            .values(processed_at=now, outcome=outcome[:64])
        )

    async def delete_before(self, before: datetime) -> None:
        await self.s.execute(sa.delete(TelegramUpdate).where(TelegramUpdate.processed_at < before))


class StoryRepo:
    """``stories``, ``claims`` and ``claim_evidence``."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, story_id: int | None) -> Story | None:
        return None if story_id is None else await self.s.get(Story, story_id)

    async def add(self, story: Story) -> Story:
        self.s.add(story)
        await self.s.flush()
        return story

    async def open_since(self, since: datetime, limit: int) -> list[Story]:
        stmt = (
            sa.select(Story)
            .where(Story.last_at >= since, Story.archived.is_(False))
            .order_by(Story.last_at.desc(), Story.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def remove(self, story: Story) -> None:
        await self.s.execute(sa.delete(StoryClaim).where(StoryClaim.story_id == story.id))
        await self.s.delete(story)
        await self.s.flush()

    async def claims(self, story_id: int) -> list[StoryClaim]:
        stmt = sa.select(StoryClaim).where(StoryClaim.story_id == story_id).order_by(StoryClaim.id)
        return list((await self.s.scalars(stmt)).all())

    async def add_claim(self, claim: StoryClaim) -> StoryClaim:
        self.s.add(claim)
        await self.s.flush()
        return claim

    async def add_evidence(
        self, claim_id: int, article_id: int, stance: str, excerpt: str, now: datetime
    ) -> None:
        stmt = _insert(self.s, ClaimEvidence).values(
            claim_id=claim_id,
            article_id=article_id,
            stance=stance,
            excerpt=excerpt[:1000],
            created_at=now,
        )
        await self.s.execute(stmt.on_conflict_do_nothing())

    async def evidence(self, claim_id: int) -> list[ClaimEvidence]:
        stmt = (
            sa.select(ClaimEvidence)
            .where(ClaimEvidence.claim_id == claim_id)
            .order_by(ClaimEvidence.id)
        )
        return list((await self.s.scalars(stmt)).all())

    async def drop_article(self, article_id: int) -> None:
        """Its claims, and what it said about the claims of others."""
        own = sa.select(StoryClaim.id).where(StoryClaim.article_id == article_id)
        await self.s.execute(
            sa.delete(ClaimEvidence).where(
                sa.or_(ClaimEvidence.article_id == article_id, ClaimEvidence.claim_id.in_(own))
            )
        )
        await self.s.execute(sa.delete(StoryClaim).where(StoryClaim.article_id == article_id))

    async def forget_before(self, before: datetime) -> None:
        old = sa.select(StoryClaim.id).where(StoryClaim.created_at < before)
        await self.s.execute(sa.delete(ClaimEvidence).where(ClaimEvidence.claim_id.in_(old)))
        await self.s.execute(sa.delete(StoryClaim).where(StoryClaim.created_at < before))
        stmt = sa.select(Story).where(Story.last_at < before, Story.archived.is_(False)).limit(1000)
        for story in (await self.s.scalars(stmt)).all():
            story.reports = [{**r, "text": ""} for r in story.reports]
            story.archived = True
        await self.s.flush()


class ReleaseRepo:
    """``release_statements``: kept for ever (small rows): they are a game's history."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def forget(self, article_id: int) -> None:
        await self.s.execute(
            sa.delete(ReleaseStatement).where(ReleaseStatement.article_id == article_id)
        )

    async def replace(self, row: ReleaseStatement) -> None:
        await self.forget(row.article_id)
        self.s.add(row)
        await self.s.flush()

    async def of(self, game_keys: Sequence[str]) -> list[ReleaseStatement]:
        stmt = (
            sa.select(ReleaseStatement)
            .where(ReleaseStatement.game_key.in_(list(game_keys)))
            .order_by(ReleaseStatement.stated_at, ReleaseStatement.article_id)
        )
        return list((await self.s.scalars(stmt)).all())

    async def like(self, key: str, limit: int = 20) -> list[str]:
        """Games whose key contains these words."""
        stmt = (
            sa.select(ReleaseStatement.game_key)
            .where(ReleaseStatement.game_key.like(f"%{_like(key)}%", escape="\\"))
            .distinct()
            .order_by(ReleaseStatement.game_key)
            .limit(limit)
        )
        return [str(k) for k in (await self.s.scalars(stmt)).all()]

    async def recent_games(self, since: datetime, limit: int = 1000) -> list[str]:
        stmt = (
            sa.select(ReleaseStatement.game_key)
            .where(ReleaseStatement.stated_at >= since)
            .distinct()
            .limit(limit)
        )
        return [str(k) for k in (await self.s.scalars(stmt)).all()]


class OfferRepo:
    """``offers``: the free games of the giveaways API."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def store(self, offers: Iterable[Offer], now: datetime) -> None:
        for o in offers:
            values = {
                "game": o.game[:300],
                "store": o.store[:64],
                "worth": o.worth[:32],
                "url": o.url,
                "starts_at": o.starts_at,
                "ends_at": o.ends_at,
                "seen_at": now,
            }
            stmt = _insert(self.s, OfferRow).values(external_id=o.external_id[:64], **values)
            await self.s.execute(
                stmt.on_conflict_do_update(index_elements=["external_id"], set_=values)
            )

    async def current(self, now: datetime, seen_since: datetime) -> list[OfferRow]:
        """Not over, and still listed by the API lately (an offer can end early)."""
        stmt = (
            sa.select(OfferRow)
            .where(OfferRow.ends_at > now, OfferRow.seen_at >= seen_since)
            .order_by(OfferRow.ends_at, OfferRow.id)
        )
        return list((await self.s.scalars(stmt)).all())

    async def delete_before(self, before: datetime) -> None:
        await self.s.execute(sa.delete(OfferRow).where(OfferRow.ends_at < before))


class CalendarRepo:
    """``calendar_entries``: the newest answer of the calendar source."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def replace(self, rows: Sequence[CalendarRow]) -> None:
        await self.s.execute(sa.delete(CalendarRow))
        self.s.add_all(rows)
        await self.s.flush()

    async def between(self, first: str, last: str) -> list[CalendarRow]:
        """Entries with an exact day, most followed first within a day."""
        stmt = (
            sa.select(CalendarRow)
            .where(CalendarRow.day >= first, CalendarRow.day <= last)
            .order_by(CalendarRow.day, CalendarRow.hypes.desc(), CalendarRow.id)
        )
        return list((await self.s.scalars(stmt)).all())

    async def like(self, key: str, limit: int = 6) -> list[CalendarRow]:
        if not key:
            return []
        stmt = (
            sa.select(CalendarRow)
            .where(CalendarRow.game_key.like(f"%{_like(key)}%", escape="\\"))
            .order_by(CalendarRow.hypes.desc(), CalendarRow.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())


class Repositories:
    """One unit of work: all repositories share one session (one transaction until commit)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = SettingsRepo(session)
        self.locks = LockRepo(session)
        self.sources = SourceRepo(session)
        self.channels = ChannelRepo(session)
        self.articles = ArticleRepo(session)
        self.posts = PostRepo(session)
        self.jobs = JobRepo(session)
        self.logs = LogRepo(session)
        self.texts = TextRepo(session)
        self.deliveries = DeliveryRepo(session)
        self.glossary = GlossaryRepo(session)
        self.ai_runs = AIRunRepo(session)
        self.reviews = ReviewRepo(session)
        self.updates = UpdateRepo(session)
        self.stories = StoryRepo(session)
        self.releases = ReleaseRepo(session)
        self.offers = OfferRepo(session)
        self.calendar = CalendarRepo(session)

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
