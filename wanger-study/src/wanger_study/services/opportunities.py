"""One opportunity from several items: what a new item means for what we already have.

Runs inside ingest, after the exact and near duplicates (services/dedup.py). The rules:
- the same opportunity with the same deadline is not posted twice;
- the institution's own word beats a report: it replaces a report that still waits, and answers one
  that is already posted («تأیید رسمی»);
- another deadline is never posted by itself: the owner sees both. If the old one is on the channel,
  the approved item goes out as a short correction in reply to it;
- the same entry of the same official source with a new, clear deadline needs nobody: the
  correction is queued at once (``correct``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from wanger_study.config.models import AppConfig, SourceConfig
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article
from wanger_study.domain.classify import Classification
from wanger_study.domain.deadlines import DeadlineSet
from wanger_study.domain.editorial import join_reasons
from wanger_study.domain.enums import (
    ArticleStatus,
    DedupLevel,
    ReplyKind,
    Stage,
)
from wanger_study.domain.freshness import deadline_passed, too_old
from wanger_study.domain.opportunities import (
    Identity,
    Match,
    OpportunityMatcher,
    Relation,
    compare,
    same_round,
)
from wanger_study.services.dedup import DedupHit

#: not posted yet: a changed or contradicted deadline sends these to the owner
WAITING = frozenset(
    {
        ArticleStatus.NEW.value,
        ArticleStatus.AI_PENDING.value,
        ArticleStatus.QUEUED.value,
        ArticleStatus.HELD.value,
    }
)
#: a correction is news for people who may act on a wrong date: before everything else
CORRECTION_PRIORITY = 900


@dataclass(slots=True)
class Decision:
    status: ArticleStatus
    reason: str | None
    hit: DedupHit | None = None
    opportunity_id: int | None = None
    reply_to_id: int | None = None
    reply_kind: ReplyKind | None = None
    #: waiting reports that this official item replaces
    supersedes: list[Article] = field(default_factory=list)
    #: a waiting item that this one contradicts, and the kind of contradiction
    disputes: tuple[Article, str] | None = None

    def hold(self, reason: str) -> None:
        self.status, self.reason, self.hit = (
            ArticleStatus.HELD,
            join_reasons(reason, self.reason if self.status is ArticleStatus.HELD else None),
            None,
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    article_id: int
    opportunity_id: int
    identity: Identity


@dataclass(frozen=True, slots=True)
class Evidence:
    """What another source says about the deadline of the same opportunity. ``relation``: our item
    compared with it (SAME: it states every date we have)."""

    article_id: int
    source: SourceConfig
    relation: Relation
    deadlines: DeadlineSet
    waiting: bool

    @property
    def confirms(self) -> bool:
        return (
            self.source.is_official
            and self.relation is Relation.SAME
            and bool(self.deadlines.exact)
        )


class OpportunityService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._opp = config.opportunities
        self._matcher = OpportunityMatcher(config)
        self._index: list[Candidate] = []  # newest first

    # ---------------------------------------------------------------- the index of a run
    async def prepare(self, repos: Repositories, now: datetime) -> None:
        since = now - timedelta(days=self._opp.window_days)
        rows = await repos.opportunities.candidates(since, self._opp.max_candidates)
        self._index = [self._candidate(row) for row in rows]

    def _candidate(self, article: Article) -> Candidate:
        assert article.opportunity_id is not None
        return Candidate(article.id, article.opportunity_id, self._identity(article))

    def _identity(self, article: Article) -> Identity:
        return self._matcher.identity(
            article.title_key, article.category, article.countries, article.levels
        )

    def identity(self, title_key: str, cls: Classification) -> Identity:
        return self._matcher.identity(title_key, cls.category, cls.countries, cls.levels)

    async def _find(
        self, repos: Repositories, identity: Identity, deadlines: DeadlineSet
    ) -> tuple[Candidate, Match] | None:
        partial: tuple[Candidate, Match] | None = None
        for candidate in self._index:
            match = self._matcher.match(identity, candidate.identity)
            if match is None or (match is Match.PARTIAL and partial is not None):
                continue
            theirs = await repos.deadlines.current(candidate.article_id)
            if not same_round(deadlines, theirs, self._opp.max_round_gap_days):
                continue
            if match is Match.EQUAL:
                return candidate, match
            partial = candidate, match
        return partial

    # ---------------------------------------------------------------- a new item
    async def decide(
        self,
        repos: Repositories,
        source: SourceConfig,
        decision: Decision,
        identity: Identity,
        deadlines: DeadlineSet,
        lead_id: int | None,
    ) -> Decision:
        """``lead_id``: the item it copies, or whose headline it repeats with another deadline."""
        lead = await repos.articles.get(lead_id) if lead_id is not None else None
        live = decision.status in (ArticleStatus.NEW, ArticleStatus.HELD)
        category = self._cfg.categories.get(identity.category)
        if decision.status is not ArticleStatus.REJECTED and category and category.opportunity:
            if lead is not None:
                if lead.category == category.id:
                    decision.opportunity_id = lead.opportunity_id
            elif (found := await self._find(repos, identity, deadlines)) is not None:
                candidate, match = found
                if match is Match.EQUAL:
                    decision.opportunity_id = candidate.opportunity_id
                elif live:
                    await self._maybe_same(repos, decision, candidate, deadlines)
        if not live:
            return decision
        members = [
            m
            for m in await repos.opportunities.members(decision.opportunity_id)
            if m.status != ArticleStatus.DUPLICATE.value
        ]
        if not members and lead is not None:
            members = [lead]
        if members:
            await self._against(repos, source, decision, deadlines, members, copy=lead is not None)
        return decision

    async def _maybe_same(
        self,
        repos: Repositories,
        decision: Decision,
        candidate: Candidate,
        deadlines: DeadlineSet,
    ) -> None:
        other = await repos.articles.get(candidate.article_id)
        if other is None or not deadlines.exact:
            return
        seen = other.status in WAITING or await repos.posts.last_shown(other.id) is not None
        theirs = await repos.deadlines.current(other.id)
        if seen and compare(deadlines, theirs) is Relation.SAME:
            decision.hold(f"maybe_same:#{other.duplicate_of_id or other.id}")

    def _official(self, article: Article) -> bool:
        source = self._cfg.source(article.source_id)
        return source is not None and source.is_official

    async def _against(
        self,
        repos: Repositories,
        source: SourceConfig,
        decision: Decision,
        deadlines: DeadlineSet,
        members: Sequence[Article],
        *,
        copy: bool,
    ) -> None:
        """Compare with the item that counts: what readers saw, else what waits (an official one
        first), else what was only seen."""
        shown = [m for m in members if await repos.posts.last_shown(m.id) is not None]
        waiting = [m for m in members if m.status in WAITING]
        target = max(
            members,
            key=lambda m: (m in shown, m in waiting, self._official(m), m.id),
        )
        posted, waits = target in shown, target in waiting
        theirs = await repos.deadlines.current(target.id)
        relation = compare(deadlines, theirs)
        if copy and not deadlines.items:
            relation = Relation.SAME  # a copy that says less
        elif copy and relation is Relation.UNKNOWN:
            relation = Relation.DIFFERENT  # it says something else about its deadline
        upgrade = source.is_official and not self._official(target)
        if relation in (Relation.SAME, Relation.MORE):
            if upgrade:
                decision.hit = None
                if posted:
                    decision.reply_to_id, decision.reply_kind = target.id, ReplyKind.CONFIRMED
                decision.supersedes = [
                    m for m in waiting if m not in shown and not self._official(m)
                ]
            elif relation is Relation.MORE:
                if posted or waits:
                    self._more(decision, target, posted=posted)
            elif posted or waits or target.status == ArticleStatus.REJECTED.value:
                decision.hit = decision.hit or DedupHit(target.id, DedupLevel.EVENT, "opportunity")
            return
        if relation is Relation.UNKNOWN:
            if posted or waits:
                self._more(decision, target, posted=posted)
            return
        theirs_group = self._cfg.source(target.source_id)
        same_group = theirs_group is not None and theirs_group.owner_group == source.owner_group
        kind = "deadline_changed" if same_group else "deadline_conflict"
        decision.hold(f"{kind}:#{target.id}")
        if posted:
            decision.reply_to_id = target.id
            decision.reply_kind = ReplyKind.DEADLINE if source.is_official else ReplyKind.UPDATE
        elif waits and source.is_official:
            decision.disputes = target, kind

    @staticmethod
    def _more(decision: Decision, target: Article, *, posted: bool) -> None:
        decision.hold(f"same_opportunity:#{target.id}")
        if posted:
            decision.reply_to_id, decision.reply_kind = target.id, ReplyKind.UPDATE

    async def apply(
        self, repos: Repositories, article: Article, decision: Decision, now: datetime
    ) -> None:
        category = self._cfg.categories.get(article.category)
        wanted = article.status != ArticleStatus.REJECTED.value
        if wanted and decision.opportunity_id is None and category and category.opportunity:
            row = await repos.opportunities.add(article.title_original, category.id, now)
            decision.opportunity_id = row.id
        article.opportunity_id = decision.opportunity_id
        article.reply_to_id = decision.reply_to_id
        article.reply_kind = decision.reply_kind.value if decision.reply_kind else None
        for report in decision.supersedes:
            await self._withdraw(repos, report)
            await repos.articles.supersede(report, article.id, now)
        if decision.disputes is not None:
            other, kind = decision.disputes
            await self._withdraw(repos, other, keep_text=True)
            before = other.status_reason if other.status == ArticleStatus.HELD.value else None
            reason = join_reasons(f"{kind}:#{article.id}", before)
            await repos.articles.set_status(other, ArticleStatus.HELD, now, reason)
        if article.opportunity_id is not None:
            self._index.insert(0, self._candidate(article))

    @staticmethod
    async def _withdraw(repos: Repositories, article: Article, *, keep_text: bool = False) -> None:
        """What was decided about an earlier version no longer counts."""
        article.approved_by = article.approved_at = None
        stages = [Stage.PUBLISH] if keep_text else [Stage.AI, Stage.PUBLISH]
        await repos.jobs.drop(article.id, stages)

    # ---------------------------------------------------------------- a changed entry
    async def changed(
        self,
        repos: Repositories,
        article: Article,
        source: SourceConfig,
        deadlines: DeadlineSet,
        doubts: str | None,
        now: datetime,
    ) -> str:
        """The source gave an entry we know another deadline (already stored). ``doubts``: why the
        screening would not let the new version out. Returns what was done."""
        await self._withdraw(repos, article, keep_text=True)
        post = await repos.posts.last_shown(article.id)
        if post is not None:
            assert post.claimed_at is not None
            said = await repos.deadlines.at(article.id, post.claimed_at)
            return await self._correct(repos, article, source, deadlines, said, doubts, now)
        root = article.duplicate_of_id
        if article.status == ArticleStatus.DUPLICATE.value:
            if not source.is_official or root is None:
                return "recorded"
            target = await repos.articles.get(root)
            theirs = await repos.deadlines.current(root)
            if target is None or compare(deadlines, theirs) is Relation.SAME:
                return "recorded"
            article.duplicate_of_id = None
            if await repos.posts.last_shown(root) is not None:
                article.reply_to_id, article.reply_kind = root, ReplyKind.DEADLINE.value
            reason = join_reasons(f"deadline_conflict:#{root}", doubts)
        elif article.status in WAITING or article.status == ArticleStatus.EXPIRED.value:
            reason = join_reasons("deadline_changed", doubts)
        else:
            return "recorded"
        article.changed_at = now
        article.summary_id = None
        await repos.jobs.drop(article.id, [Stage.AI])
        await repos.articles.set_status(article, ArticleStatus.HELD, now, reason)
        return "held"

    async def _correct(
        self,
        repos: Repositories,
        article: Article,
        source: SourceConfig,
        deadlines: DeadlineSet,
        said: DeadlineSet,
        doubts: str | None,
        now: datetime,
    ) -> str:
        if deadlines.signature == said.signature:  # changed back before the correction went out
            await repos.articles.set_status(
                article, ArticleStatus.PUBLISHED, now, "the deadline is again what was posted"
            )
            return "changed_back"
        if said.expired(now) and deadlines.expired(now):
            return "recorded"  # it was over and it is over: nobody is misled
        article.revision = await repos.posts.next_revision(article.id)
        article.reply_to_id, article.reply_kind = article.id, ReplyKind.DEADLINE.value
        article.changed_at = now
        clear = bool(deadlines.exact or deadlines.rolling) and not deadlines.unclear
        if doubts or not clear or not source.is_official:
            reason = join_reasons("deadline_changed_after_post", doubts)
            await repos.articles.set_status(article, ArticleStatus.HELD, now, reason)
            return "held"
        await repos.articles.set_status(
            article, ArticleStatus.QUEUED, now, "deadline_changed_after_post"
        )
        await repos.jobs.enqueue(article.id, Stage.PUBLISH, now, CORRECTION_PRIORITY, reset=True)
        return "correction_queued"

    # ---------------------------------------------------------------- several sources
    async def evidence(self, repos: Repositories, article: Article) -> list[Evidence]:
        """What the other sources of this opportunity say, copies included."""
        own = self._cfg.source(article.source_id)
        mine = await repos.deadlines.current(article.id)
        found: list[Evidence] = []
        for other in await repos.opportunities.members(article.opportunity_id):
            source = self._cfg.source(other.source_id)
            if other.id == article.id or source is None:
                continue
            if own is not None and source.owner_group == own.owner_group:
                continue  # one institution is one source
            theirs = await repos.deadlines.current(other.id)
            waiting = other.status in WAITING
            found.append(Evidence(other.id, source, compare(mine, theirs), theirs, waiting))
        return found


def over(
    article: Article, deadlines: DeadlineSet, now: datetime, max_age_hours: float
) -> str | None:
    """Why a waiting item can no longer go out. A correction may name a deadline that has passed:
    it offers nothing, it takes back a wrong date."""
    if too_old(article.changed_at or article.effective_at, now, max_age_hours):
        return "too old"
    if not is_correction(article) and deadline_passed(article.category, deadlines, now):
        return "the deadline has passed"
    return None


def closed_as(article: Article, status: ArticleStatus) -> ArticleStatus:
    """A correction that will not be sent leaves its item what it is: published."""
    return ArticleStatus.PUBLISHED if corrects_itself(article) else status


def is_correction(article: Article) -> bool:
    """A short post that only corrects a deadline (its own post's, or another item's)."""
    return article.reply_kind == ReplyKind.DEADLINE.value


def corrects_itself(article: Article) -> bool:
    return is_correction(article) and article.reply_to_id == article.id
