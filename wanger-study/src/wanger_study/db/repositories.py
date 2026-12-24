"""All SQL lives here (ORM / parameterized statements only — never string-built SQL)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from wanger_study.config.models import AppConfig, SourceConfig
from wanger_study.db.tables import (
    AIRun,
    Article,
    ArticleDeadline,
    Broadcast,
    BroadcastDelivery,
    Channel,
    Notice,
    Opportunity,
    ProcessingJob,
    PublishedPost,
    RequiredChannel,
    ReviewRequest,
    SavedCall,
    Setting,
    Source,
    SourceHealth,
    Summary,
    SystemLog,
    TaxonomyTerm,
    TelegramUpdate,
    User,
)
from wanger_study.domain.article import ArticleDraft
from wanger_study.domain.deadlines import Deadline, DeadlineSet
from wanger_study.domain.enums import (
    ArticleStatus,
    BroadcastStatus,
    ChannelRole,
    DeadlineStatus,
    DedupLevel,
    DeliveryStatus,
    JobStatus,
    NoticeKind,
    PostStatus,
    ReplyKind,
    Stage,
)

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
    digest = hashlib.blake2b(f"wanger_study:{name}".encode(), digest_size=8).digest()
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


class TaxonomyRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def sync(self, config: AppConfig, now: datetime) -> int:
        """Mirror the taxonomy files (a term removed from its file stays, inactive)."""
        terms: list[tuple[str, str, str, str | None, bool]] = [
            *(
                ("country", c.id, c.name_fa, c.hashtag, c.active)
                for c in config.countries.countries
            ),
            *(("level", t.id, t.name_fa, None, t.active) for t in config.levels.levels),
            *(("field", t.id, t.name_fa, None, t.active) for t in config.fields_of_study.fields),
            *(
                ("category", c.id, c.name_fa, c.hashtag, c.active)
                for c in config.categories.categories
            ),
        ]
        for kind, term_id, name_fa, hashtag, active in terms:
            values = {"name_fa": name_fa, "hashtag": hashtag, "active": active, "updated_at": now}
            stmt = _insert(self.s, TaxonomyTerm).values(
                kind=kind, id=term_id, created_at=now, **values
            )
            await self.s.execute(
                stmt.on_conflict_do_update(index_elements=["kind", "id"], set_=values)
            )
        known = {(kind, term_id) for kind, term_id, *_ in terms}
        for row in await self.all():
            if (row.kind, row.id) not in known and row.active:
                row.active = False
                row.updated_at = now
        await self.s.flush()
        return len(terms)

    async def all(self) -> list[TaxonomyTerm]:
        stmt = sa.select(TaxonomyTerm).order_by(TaxonomyTerm.kind, TaxonomyTerm.id)
        return list((await self.s.scalars(stmt.execution_options(populate_existing=True))).all())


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
                "default_category": cfg.default_category,
                "excerpt": cfg.excerpt,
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

    async def ensure(self, chat_key: str, role: ChannelRole, name: str, now: datetime) -> Channel:
        """The channel row for a chat (created on first use; role/name follow the env)."""
        stmt = _insert(self.s, Channel).values(
            telegram_chat_id=chat_key,
            name=name,
            role=role.value,
            active=True,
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


@dataclass(frozen=True, slots=True)
class NearCandidate:
    article_id: int
    simhash: int | None
    token_count: int
    title_key: str
    original_id: int
    effective_at: datetime
    deadline_key: str = ""


class ArticleRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, article_id: int) -> Article | None:
        return await self.s.get(Article, article_id)

    async def known(self, source_id: str, external_ids: Sequence[str]) -> dict[str, Article]:
        """The entries of this source that are stored already, by external id."""
        if not external_ids:
            return {}
        rows = await self.s.scalars(
            sa.select(Article).where(
                Article.source_id == source_id, Article.external_id.in_(list(external_ids))
            )
        )
        return {row.external_id: row for row in rows.all()}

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

        The same text counts only within ``window`` of the item's own time: institutions reuse
        one headline every year ("Applications are now open")."""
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
                Article.deadline_key,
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
                deadline_key=r[6],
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
            ArticleStatus.HELD,
            ArticleStatus.AI_PENDING,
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

    async def held_without_text(self, limit: int) -> list[Article]:
        """Held items nobody has tried to write a Persian text for."""
        job = sa.select(ProcessingJob.id).where(
            ProcessingJob.article_id == Article.id, ProcessingJob.stage == Stage.AI.value
        )
        stmt = (
            sa.select(Article)
            .where(
                Article.status == ArticleStatus.HELD.value,
                Article.summary_id.is_(None),
                # the bot writes a correction itself
                Article.reply_kind.is_distinct_from(ReplyKind.DEADLINE.value),
                ~job.exists(),
            )
            .order_by(Article.id)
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

    async def on_channel(
        self, channel_key: str, categories: Sequence[str], limit: int
    ) -> list[tuple[Article, PublishedPost]]:
        """Published items with their first post in this channel, the newest post first."""
        stmt = (
            sa.select(Article, PublishedPost)
            .join(PublishedPost, PublishedPost.article_id == Article.id)
            .join(Channel, Channel.id == PublishedPost.channel_id)
            .where(
                Article.status == ArticleStatus.PUBLISHED.value,
                Article.category.in_(categories),
                Channel.telegram_chat_id == channel_key,
                PublishedPost.status == PostStatus.SENT.value,
                PublishedPost.revision == 0,
            )
            .order_by(PublishedPost.id.desc())
            .limit(limit)
        )
        return [(article, post) for article, post in (await self.s.execute(stmt)).all()]

    async def deadline_answers(self, article_ids: Sequence[int]) -> list[Article]:
        """Items that correct the deadline of these (a self-correction included)."""
        if not article_ids:
            return []
        stmt = sa.select(Article).where(
            Article.reply_to_id.in_(article_ids), Article.reply_kind == ReplyKind.DEADLINE.value
        )
        return list((await self.s.scalars(stmt)).all())

    async def week_counts(self, since: datetime, until: datetime) -> dict[str, int]:
        """What became of the items that arrived in this time (the first fetch aside)."""
        stmt = (
            sa.select(Article.status, sa.func.count())
            .where(
                Article.fetched_at >= since,
                Article.fetched_at < until,
                Article.status != ArticleStatus.BASELINE.value,
            )
            .group_by(Article.status)
        )
        return {status: int(n) for status, n in (await self.s.execute(stmt)).all()}

    async def supersede(self, article: Article, by_id: int, now: datetime) -> None:
        """An official item takes the place of this one, and of its copies: chains never form."""
        await self.s.execute(
            sa.update(Article)
            .where(Article.duplicate_of_id == article.id)
            .values(duplicate_of_id=by_id)
        )
        await self.mark_duplicate(article, by_id, DedupLevel.EVENT, "official", now)

    async def status_counts(self) -> dict[str, int]:
        stmt = sa.select(Article.status, sa.func.count()).group_by(Article.status)
        return {status: int(count) for status, count in (await self.s.execute(stmt)).all()}


class DeadlineRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def replace(self, article: Article, deadlines: DeadlineSet, now: datetime) -> None:
        """Store what the source says now; what it said before is kept as superseded."""
        await self.s.execute(
            sa.update(ArticleDeadline)
            .where(
                ArticleDeadline.article_id == article.id, ArticleDeadline.superseded_at.is_(None)
            )
            .values(superseded_at=now)
        )
        for position, item in enumerate(deadlines.items):
            self.s.add(
                ArticleDeadline(
                    article_id=article.id,
                    position=position,
                    status=item.status.value,
                    raw=item.raw,
                    context=item.context,
                    year=item.year,
                    month=item.month,
                    day=item.day,
                    due_date=item.date,
                    at_time=item.at_time.strftime("%H:%M") if item.at_time else None,
                    time_text=item.time_text[:40] if item.time_text else None,
                    tz_text=item.tz_text[:40] if item.tz_text else None,
                    utc_offset=item.utc_offset,
                    at_utc=item.at_utc,
                    label=item.label[:60] if item.label else None,
                    created_at=now,
                )
            )
        article.deadline_key = deadlines.signature
        article.updated_at = now
        await self.s.flush()

    async def history(self, article_id: int) -> list[ArticleDeadline]:
        stmt = (
            sa.select(ArticleDeadline)
            .where(ArticleDeadline.article_id == article_id)
            .order_by(ArticleDeadline.id)
            .execution_options(populate_existing=True)
        )
        return list((await self.s.scalars(stmt)).all())

    async def current(self, article_id: int) -> DeadlineSet:
        return self._set([r for r in await self.history(article_id) if r.superseded_at is None])

    async def current_of(self, article_ids: Sequence[int]) -> dict[int, DeadlineSet]:
        stmt = (
            sa.select(ArticleDeadline)
            .where(
                ArticleDeadline.article_id.in_(article_ids),
                ArticleDeadline.superseded_at.is_(None),
            )
            .order_by(ArticleDeadline.article_id, ArticleDeadline.position)
        )
        rows: dict[int, list[ArticleDeadline]] = {}
        for row in (await self.s.scalars(stmt)).all():
            rows.setdefault(row.article_id, []).append(row)
        return {article_id: self._set(found) for article_id, found in rows.items()}

    async def at(self, article_id: int, moment: datetime) -> DeadlineSet:
        """What the item said at that moment (what a post told its readers)."""
        return self._set(
            [
                r
                for r in await self.history(article_id)
                if r.created_at <= moment and (r.superseded_at is None or r.superseded_at > moment)
            ]
        )

    @staticmethod
    def _set(rows: list[ArticleDeadline]) -> DeadlineSet:
        return DeadlineSet(
            [
                Deadline(
                    status=DeadlineStatus(r.status),
                    raw=r.raw,
                    context=r.context,
                    year=r.year,
                    month=r.month,
                    day=r.day,
                    at_time=time.fromisoformat(r.at_time) if r.at_time else None,
                    time_text=r.time_text,
                    tz_text=r.tz_text,
                    utc_offset=r.utc_offset,
                    label=r.label,
                )
                for r in rows
            ]
        )


def idempotency_key(article_id: int, channel_id: int, revision: int = 0) -> str:
    key = f"article:{article_id}:channel:{channel_id}"
    return f"{key}:revision:{revision}" if revision else key


class OpportunityRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, name: str, category: str, now: datetime) -> Opportunity:
        row = Opportunity(name=name, category=category, created_at=now)
        self.s.add(row)
        await self.s.flush()
        return row

    async def candidates(self, since: datetime, limit: int) -> list[Article]:
        """Recent items that belong to an opportunity, newest first."""
        stmt = (
            sa.select(Article)
            .where(Article.opportunity_id.is_not(None), Article.fetched_at >= since)
            .order_by(Article.id.desc())
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def members(self, opportunity_id: int | None) -> list[Article]:
        if opportunity_id is None:
            return []
        stmt = (
            sa.select(Article).where(Article.opportunity_id == opportunity_id).order_by(Article.id)
        )
        return list((await self.s.scalars(stmt)).all())


class PostRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, key: str) -> PublishedPost | None:
        return await self.s.scalar(
            sa.select(PublishedPost)
            .where(PublishedPost.idempotency_key == key)
            .execution_options(populate_existing=True)
        )

    async def last_shown(
        self, article_id: int, channel_id: int | None = None
    ) -> PublishedPost | None:
        """The newest post of an item that people saw, or may have seen."""
        stmt = sa.select(PublishedPost).where(
            PublishedPost.article_id == article_id,
            PublishedPost.status.in_([PostStatus.SENT.value, PostStatus.UNCERTAIN.value]),
        )
        if channel_id is not None:
            stmt = stmt.where(PublishedPost.channel_id == channel_id)
        return await self.s.scalar(stmt.order_by(PublishedPost.id.desc()).limit(1))

    async def next_revision(self, article_id: int) -> int:
        last = await self.s.scalar(
            sa.select(sa.func.max(PublishedPost.revision)).where(
                PublishedPost.article_id == article_id
            )
        )
        return 0 if last is None else int(last) + 1

    async def claim(
        self,
        *,
        article_id: int,
        channel_id: int,
        revision: int = 0,
        run_id: str,
        now: datetime,
        max_attempts: int,
    ) -> PublishedPost | None:
        """Atomically take the right to send. None → someone else holds it, or it is done."""
        key = idempotency_key(article_id, channel_id, revision)
        stmt = (
            _insert(self.s, PublishedPost)
            .values(
                idempotency_key=key,
                article_id=article_id,
                channel_id=channel_id,
                revision=revision,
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

    async def week(
        self, channel_key: str, since: datetime, until: datetime
    ) -> tuple[dict[str, int], int]:
        """Posts per category, and the number of corrections."""
        correction = sa.or_(
            PublishedPost.revision > 0,
            Article.reply_kind.is_not_distinct_from(ReplyKind.DEADLINE.value)
            & (Article.reply_to_id != Article.id),
        )
        stmt = (
            sa.select(Article.category, correction, sa.func.count())
            .join(PublishedPost, PublishedPost.article_id == Article.id)
            .join(Channel, Channel.id == PublishedPost.channel_id)
            .where(
                Channel.telegram_chat_id == channel_key,
                PublishedPost.status == PostStatus.SENT.value,
                PublishedPost.sent_at >= since,
                PublishedPost.sent_at < until,
            )
            .group_by(Article.category, correction)
        )
        counts: dict[str, int] = {}
        corrections = 0
        for category, is_correction, n in (await self.s.execute(stmt)).all():
            if is_correction:
                corrections += int(n)
            else:
                counts[category or ""] = int(n)
        return counts, corrections

    async def sent_after(
        self, channel_key: str, cursor: tuple[datetime, int], limit: int
    ) -> list[tuple[PublishedPost, Article]]:
        """In the order they were sent. ``cursor``: (sent_at, id) of the last one already seen."""
        at, last_id = cursor
        stmt = (
            sa.select(PublishedPost, Article)
            .join(Article, Article.id == PublishedPost.article_id)
            .join(Channel, Channel.id == PublishedPost.channel_id)
            .where(
                Channel.telegram_chat_id == channel_key,
                PublishedPost.status == PostStatus.SENT.value,
                sa.or_(
                    PublishedPost.sent_at > at,
                    sa.and_(PublishedPost.sent_at == at, PublishedPost.id > last_id),
                ),
            )
            .order_by(PublishedPost.sent_at, PublishedPost.id)
            .limit(limit)
        )
        return [(post, article) for post, article in (await self.s.execute(stmt)).all()]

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


class NoticeRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _get(self, key: str) -> Notice | None:
        stmt = sa.select(Notice).where(Notice.key == key)
        return await self.s.scalar(stmt.execution_options(populate_existing=True))

    async def done(self, key: str) -> bool:
        """Sent, on its way, or its outcome is unknown: not to be sent again."""
        row = await self._get(key)
        return row is not None and row.status != PostStatus.FAILED.value

    async def claim(
        self,
        *,
        key: str,
        kind: NoticeKind,
        chat: str,
        article_id: int | None,
        now: datetime,
        max_attempts: int,
    ) -> Notice | None:
        """Atomically take the right to send. None → it is sent, or somebody else holds it."""
        values = {"status": PostStatus.CLAIMED.value, "claimed_at": now}
        stmt = (
            _insert(self.s, Notice)
            .values(
                key=key,
                kind=kind.value,
                chat=chat,
                article_id=article_id,
                message_ids=[],
                attempts=1,
                **values,
            )
            .on_conflict_do_nothing()
            .returning(Notice.id)
        )
        if (await self.s.execute(stmt)).first() is None:
            retried = await self.s.execute(
                sa.update(Notice)
                .where(
                    Notice.key == key,
                    Notice.status == PostStatus.FAILED.value,
                    Notice.attempts < max_attempts,
                )
                .values(attempts=Notice.attempts + 1, **values)
                .returning(Notice.id)
            )
            if retried.first() is None:
                return None
        return await self._get(key)

    async def finish(
        self,
        row: Notice,
        status: PostStatus,
        now: datetime,
        *,
        message_ids: list[int] | None = None,
        text: str | None = None,
        error: str | None = None,
    ) -> None:
        row.status = status.value
        row.message_ids = message_ids or []
        row.text = text
        row.error = error[:500] if error else None
        if status is PostStatus.SENT:
            row.sent_at = now
        await self.s.flush()

    async def sent_after(self, chat: str, cursor: tuple[datetime, int], limit: int) -> list[Notice]:
        at, last_id = cursor
        stmt = (
            sa.select(Notice)
            .where(
                Notice.chat == chat,
                Notice.status == PostStatus.SENT.value,
                sa.or_(Notice.sent_at > at, sa.and_(Notice.sent_at == at, Notice.id > last_id)),
            )
            .order_by(Notice.sent_at, Notice.id)
            .limit(limit)
        )
        return list((await self.s.scalars(stmt)).all())

    async def expire_claims(self, older_than: datetime, now: datetime) -> int:
        result = await self.s.execute(
            sa.update(Notice)
            .where(Notice.status == PostStatus.CLAIMED.value, Notice.claimed_at < older_than)
            .values(status=PostStatus.UNCERTAIN.value, error="a run stopped mid-send")
            .returning(Notice.id)
        )
        return len(result.all())

    async def count(self, kind: NoticeKind, since: datetime, until: datetime) -> int:
        stmt = (
            sa.select(sa.func.count())
            .select_from(Notice)
            .where(Notice.kind == kind.value, Notice.sent_at >= since, Notice.sent_at < until)
        )
        return int(await self.s.scalar(stmt) or 0)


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

    async def drop(self, article_id: int, stages: Sequence[Stage]) -> None:
        """The work was for a version of the item that no longer exists."""
        await self.s.execute(
            sa.delete(ProcessingJob).where(
                ProcessingJob.article_id == article_id,
                ProcessingJob.stage.in_([s.value for s in stages]),
            )
        )

    async def enqueue(
        self, article_id: int, stage: Stage, now: datetime, priority: int, *, reset: bool = False
    ) -> None:
        """``reset``: start again even if this stage ran before (the owner approved the item)."""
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
        if not reset:
            await self.s.execute(stmt.on_conflict_do_nothing(index_elements=keys))
            return
        fresh = {
            "status": JobStatus.PENDING.value,
            "priority": priority,
            "attempts": 0,
            "available_at": now,
            "locked_by": None,
            "locked_until": None,
            "error": None,
            "finished_at": None,
            "updated_at": now,
        }
        await self.s.execute(stmt.on_conflict_do_update(index_elements=keys, set_=fresh))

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


class AIRunRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, run: AIRun) -> AIRun:
        self.s.add(run)
        await self.s.flush()
        return run

    async def count_since(self, since: datetime) -> int:
        """Calls since ``since`` (the provider's quota day); failed ones count as well."""
        stmt = sa.select(sa.func.count()).select_from(AIRun).where(AIRun.started_at >= since)
        return int(await self.s.scalar(stmt) or 0)


class SummaryRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, summary: Summary) -> Summary:
        self.s.add(summary)
        await self.s.flush()
        return summary

    async def get(self, summary_id: int | None) -> Summary | None:
        return None if summary_id is None else await self.s.get(Summary, summary_id)

    async def many(self, summary_ids: Sequence[int]) -> dict[int, Summary]:
        stmt = sa.select(Summary).where(Summary.id.in_(summary_ids))
        return {row.id: row for row in (await self.s.scalars(stmt)).all()}


class ReviewRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, request: ReviewRequest) -> ReviewRequest:
        self.s.add(request)
        await self.s.flush()
        return request

    async def needing_cards(self, limit: int, *, wait_for_ai: bool) -> list[Article]:
        """Held items without an open card, oldest first. ``wait_for_ai``: one whose Persian text
        is still being written gets its card afterwards."""
        card = sa.select(ReviewRequest.id).where(
            ReviewRequest.article_id == Article.id,
            ReviewRequest.kind == "card",
            ReviewRequest.status == "open",
        )
        stmt = sa.select(Article).where(Article.status == ArticleStatus.HELD.value, ~card.exists())
        if wait_for_ai:
            job = sa.select(ProcessingJob.id).where(
                ProcessingJob.article_id == Article.id,
                ProcessingJob.stage == Stage.AI.value,
                ProcessingJob.status.in_([JobStatus.PENDING.value, JobStatus.RUNNING.value]),
            )
            stmt = stmt.where(~job.exists())
        return list((await self.s.scalars(stmt.order_by(Article.id).limit(limit))).all())

    async def open_for(self, article_id: int) -> list[ReviewRequest]:
        stmt = sa.select(ReviewRequest).where(
            ReviewRequest.article_id == article_id, ReviewRequest.status == "open"
        )
        return list((await self.s.scalars(stmt)).all())

    async def open_cards(self) -> list[tuple[ReviewRequest, Article]]:
        stmt = (
            sa.select(ReviewRequest, Article)
            .join(Article, Article.id == ReviewRequest.article_id)
            .where(ReviewRequest.kind == "card", ReviewRequest.status == "open")
            .order_by(ReviewRequest.id)
        )
        return [(request, article) for request, article in (await self.s.execute(stmt)).all()]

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


class UpdateRepo:
    """``telegram_updates``: the inbox of getUpdates (stored before the offset moves)."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def store(
        self,
        raw: Sequence[dict[str, Any]],
        kinds: Sequence[tuple[str, bool]],
        now: datetime,
    ) -> int:
        stored = 0
        for item, (kind, keep) in zip(raw, kinds, strict=True):
            stmt = (
                _insert(self.s, TelegramUpdate)
                .values(
                    update_id=int(item["update_id"]),
                    kind=kind,
                    payload=item if keep else sa.null(),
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

    async def mark(
        self, row: TelegramUpdate, outcome: str, now: datetime, *, forget: bool = False
    ) -> None:
        """``forget``: drop the content (what a user wrote is not kept after the answer)."""
        row.processed_at = now
        if forget:
            row.payload = sa.null()
        row.outcome = outcome[:64]
        await self.s.flush()


class UserRepo:
    """Users and what they saved. ``delete`` removes every row that carries their id."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, user_id: int) -> User | None:
        return await self.s.get(User, user_id)

    async def seen(
        self, user_id: int, language: str, remind_days: Sequence[int], now: datetime
    ) -> User:
        user = await self.get(user_id)
        if user is None:
            user = User(
                id=user_id, language=language, remind_days=list(remind_days), created_at=now
            )
            self.s.add(user)
        user.last_seen_at = now
        user.blocked_at = None
        await self.s.flush()
        return user

    async def count(self) -> int:
        """People who can be written to."""
        stmt = sa.select(sa.func.count()).select_from(User).where(User.blocked_at.is_(None))
        return int(await self.s.scalar(stmt) or 0)

    async def stats(self, since: datetime) -> tuple[int, int, int]:
        """(all, active since, saved opportunities)"""
        active = sa.select(sa.func.count()).select_from(User).where(User.last_seen_at >= since)
        saved = sa.select(sa.func.count()).select_from(SavedCall)
        return (
            await self.count(),
            int(await self.s.scalar(active) or 0),
            int(await self.s.scalar(saved) or 0),
        )

    async def block(self, user_id: int, now: datetime) -> None:
        """They blocked the bot: nothing is sent any more."""
        await self.s.execute(
            sa.update(User)
            .where(User.id == user_id, User.blocked_at.is_(None))
            .values(blocked_at=now)
        )

    async def delete(self, user_id: int) -> None:
        personal = [NoticeKind.PERSONAL.value, NoticeKind.PERSONAL_CHANGE.value]
        for stmt in (
            sa.delete(SavedCall).where(SavedCall.user_id == user_id),
            sa.delete(BroadcastDelivery).where(BroadcastDelivery.user_id == user_id),
            sa.delete(Notice).where(Notice.chat == str(user_id), Notice.kind.in_(personal)),
            sa.delete(User).where(User.id == user_id),
        ):
            await self.s.execute(stmt)

    async def delete_blocked(self, now: datetime, days: int) -> int:
        stmt = sa.select(User.id).where(User.blocked_at < now - timedelta(days=days))
        gone = list((await self.s.scalars(stmt)).all())
        for user_id in gone:
            await self.delete(user_id)
        return len(gone)

    # -- saved opportunities
    async def saved(self, user_id: int) -> list[SavedCall]:
        stmt = sa.select(SavedCall).where(SavedCall.user_id == user_id)
        return list((await self.s.scalars(stmt.order_by(SavedCall.created_at))).all())

    async def all_saved(self) -> list[tuple[User, SavedCall]]:
        stmt = (
            sa.select(User, SavedCall)
            .join(SavedCall, SavedCall.user_id == User.id)
            .where(User.blocked_at.is_(None))
            .order_by(User.id, SavedCall.created_at)
        )
        return [(user, saved) for user, saved in (await self.s.execute(stmt)).all()]

    async def save(self, user_id: int, call_key: str, deadline_key: str, now: datetime) -> None:
        await self.s.execute(
            _insert(self.s, SavedCall)
            .values(user_id=user_id, call_key=call_key, deadline_key=deadline_key, created_at=now)
            .on_conflict_do_nothing()
        )

    async def unsave(self, user_id: int, call_key: str) -> None:
        await self.s.execute(
            sa.delete(SavedCall).where(SavedCall.user_id == user_id, SavedCall.call_key == call_key)
        )

    async def drop_saved(self, call_keys: Sequence[str]) -> None:
        """These opportunities are over."""
        if call_keys:
            await self.s.execute(sa.delete(SavedCall).where(SavedCall.call_key.in_(call_keys)))


class RequiredChannelRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def all(self) -> list[RequiredChannel]:
        stmt = sa.select(RequiredChannel).order_by(RequiredChannel.id)
        return list((await self.s.scalars(stmt)).all())

    async def add(self, channel: RequiredChannel) -> None:
        """A new demand counts at once: nobody's earlier check covers it."""
        self.s.add(channel)
        await self.s.execute(sa.update(User).values(member_until=None))
        await self.s.flush()

    async def delete(self, channel: RequiredChannel) -> None:
        await self.s.delete(channel)
        await self.s.flush()


class BroadcastRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def add(self, row: Broadcast) -> Broadcast:
        self.s.add(row)
        await self.s.flush()
        return row

    async def get(self, broadcast_id: int) -> Broadcast | None:
        return await self.s.get(Broadcast, broadcast_id)

    async def start(self, row: Broadcast, now: datetime) -> int:
        """Fix the recipients: everyone who can be written to now."""
        people = list(
            (await self.s.scalars(sa.select(User.id).where(User.blocked_at.is_(None)))).all()
        )
        self.s.add_all(
            BroadcastDelivery(
                broadcast_id=row.id, user_id=user_id, status=DeliveryStatus.PENDING.value
            )
            for user_id in people
        )
        row.status = BroadcastStatus.SENDING.value
        await self.s.flush()
        return len(people)

    async def sending(self) -> list[Broadcast]:
        stmt = sa.select(Broadcast).where(Broadcast.status == BroadcastStatus.SENDING.value)
        return list((await self.s.scalars(stmt.order_by(Broadcast.id))).all())

    async def claim(self, broadcast_id: int, now: datetime) -> int | None:
        """The next person; None: nobody is left."""
        table = BroadcastDelivery
        pending = (
            sa.select(table.user_id)
            .where(
                table.broadcast_id == broadcast_id,
                table.status == DeliveryStatus.PENDING.value,
            )
            .order_by(table.user_id)
            .limit(1)
        )
        if _dialect(self.s) == "postgresql":
            pending = pending.with_for_update(skip_locked=True)
        stmt = (
            sa.update(table)
            .where(table.broadcast_id == broadcast_id, table.user_id == pending.scalar_subquery())
            .values(status=DeliveryStatus.CLAIMED.value, claimed_at=now)
            .returning(table.user_id)
            .execution_options(synchronize_session=False)
        )
        return await self.s.scalar(stmt)

    async def record(self, broadcast_id: int, user_id: int, status: DeliveryStatus) -> None:
        await self.s.execute(
            sa.update(BroadcastDelivery)
            .where(
                BroadcastDelivery.broadcast_id == broadcast_id,
                BroadcastDelivery.user_id == user_id,
            )
            .values(status=status.value)
            .execution_options(synchronize_session=False)
        )

    async def expire_claims(self, older_than: datetime) -> None:
        """A crash during the copy: it may have arrived."""
        await self.s.execute(
            sa.update(BroadcastDelivery)
            .where(
                BroadcastDelivery.status == DeliveryStatus.CLAIMED.value,
                BroadcastDelivery.claimed_at < older_than,
            )
            .values(status=DeliveryStatus.UNCERTAIN.value)
            .execution_options(synchronize_session=False)
        )

    async def counts(self, broadcast_id: int) -> dict[str, int]:
        table = BroadcastDelivery
        stmt = (
            sa.select(table.status, sa.func.count())
            .where(table.broadcast_id == broadcast_id)
            .group_by(table.status)
        )
        return {status: int(n) for status, n in (await self.s.execute(stmt)).all()}


class Repositories:
    """One unit of work: all repositories share one session (one transaction until commit)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.settings = SettingsRepo(session)
        self.locks = LockRepo(session)
        self.taxonomy = TaxonomyRepo(session)
        self.sources = SourceRepo(session)
        self.channels = ChannelRepo(session)
        self.articles = ArticleRepo(session)
        self.deadlines = DeadlineRepo(session)
        self.opportunities = OpportunityRepo(session)
        self.posts = PostRepo(session)
        self.notices = NoticeRepo(session)
        self.jobs = JobRepo(session)
        self.logs = LogRepo(session)
        self.ai_runs = AIRunRepo(session)
        self.summaries = SummaryRepo(session)
        self.reviews = ReviewRepo(session)
        self.updates = UpdateRepo(session)
        self.users = UserRepo(session)
        self.required = RequiredChannelRepo(session)
        self.broadcasts = BroadcastRepo(session)

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()
