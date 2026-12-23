"""STORIES: every prepared report finds (or opens) its story. Called by the AI stage:

- ``attach_before_ai``: a plain repeat of a story whose post is already prepared is merged without
  an AI call. Anything that disagrees, is official for the first time or brings a new figure is not
  a plain repeat;
- ``place`` (after the guards, before the route): the story and the report's role;
- ``after_route``: claims and evidence, and the lead's confidence with the new source count.

Everything is read from the SOURCE texts (domain/stories.py), so a wrong AI draft can neither
create nor hide a contradiction. A contradiction is never resolved here: both reports wait for the
owner, who sees both values (``rejected`` below is his answer).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_trade.config.models import AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article, Claim, Evidence, StoryCluster
from wanger_trade.domain import scoring
from wanger_trade.domain import stories as st
from wanger_trade.domain.enums import (
    PUBLISHED_LIKE,
    ArticleStatus,
    EventType,
    StoryRole,
    StoryStatus,
)
from wanger_trade.domain.finance_guard import FinanceGuard
from wanger_trade.domain.summary import SummaryDraft
from wanger_trade.domain.text import truncate
from wanger_trade.services.context import RunContext

NAME_TYPES = frozenset({"person", "organization", "company"})
TEXT_CHARS = 1500  # of the source text, kept for comparison; never published
MAX_CLAIMS = 5
REJECTED = "rejected"  # role of a report the owner refused: it no longer counts
SENT = frozenset(s.value for s in PUBLISHED_LIKE)
WAITING = frozenset({ArticleStatus.PENDING_REVIEW.value, ArticleStatus.HELD.value})
#: the story's post exists or is on its way
ALIVE = SENT | WAITING | {ArticleStatus.QUEUED.value, ArticleStatus.PREVIEWED.value}
#: a lead that waits only because of its own text: a better report takes its place
WEAK = ("guard_failed", "insufficient_information", "low_confidence", "below_auto_threshold")


@dataclass(slots=True)
class Placement:
    story: StoryCluster
    role: StoryRole
    report: st.Report
    contradicted: bool = False
    #: hold reasons of the story's earlier reports: they hold this one too
    sensitive: list[str] = field(default_factory=list)


def refused(article: Article | None) -> bool:
    """The owner said no to it (not the screening)."""
    return (
        article is not None
        and article.status == ArticleStatus.REJECTED.value
        and (article.review_reason or "").startswith("rejected by")
    )


class StoryService:
    def __init__(self, config: AppConfig, finance: FinanceGuard) -> None:
        self._cfg = config
        self._s = config.pipeline.stories
        self._reader = st.ReportReader(config, finance)
        self._comparer = st.Comparer(self._s)
        self._cache: dict[tuple[int, int], st.Report] = {}  # (story, article) → its reading

    @property
    def enabled(self) -> bool:
        return self._s.enabled

    def start(self) -> None:
        """A new run: forget the last one's readings."""
        self._cache.clear()

    # ---------------------------------------------------------------- reading
    def _read(self, article: Article, text: str, event: EventType, names: list[str]) -> st.Report:
        source = self._cfg.source(article.source_id)
        return self._reader.read(
            text[:TEXT_CHARS],
            article.language,
            event=event,
            source=source.name if source else article.source_id,
            owner_group=source.owner_group if source else article.source_id,
            reliability=source.reliability_score if source else 50,
            official=source is not None and source.is_official,
            at=article.effective_at,
            assets=article.assets or [],
            names=names,
        )

    @staticmethod
    def _entry(article: Article, report: st.Report, names: list[str]) -> dict[str, Any]:
        return {
            "article_id": article.id,
            "source_id": article.source_id,
            "source": report.source,
            "owner_group": report.owner_group,
            "reliability": report.reliability,
            "official": report.official,
            "at": report.at.isoformat(),
            "language": article.language,
            "event": report.topic.event.value,
            "assets": list(article.assets or []),
            "names": names,
            "text": report.text,
            "role": StoryRole.LEAD.value,
        }

    def _report(self, story: StoryCluster, entry: dict[str, Any]) -> st.Report:
        key = (story.id, int(entry["article_id"]))
        if key not in self._cache:
            self._cache[key] = self._reader.read(
                entry["text"],
                entry["language"],
                event=EventType(entry["event"]),
                source=entry["source"],
                owner_group=entry["owner_group"],
                reliability=int(entry["reliability"]),
                official=bool(entry["official"]),
                at=datetime.fromisoformat(entry["at"]),
                assets=entry["assets"],
                names=entry["names"],
            )
        return self._cache[key]

    def _agreeing(self, story: StoryCluster) -> list[dict[str, Any]]:
        out = (StoryRole.CONTRADICTION.value, REJECTED)
        return [e for e in story.reports if e["role"] not in out]

    async def _find(
        self, repos: Repositories, ctx: RunContext, report: st.Report, *, named: bool
    ) -> StoryCluster | None:
        since = ctx.now() - timedelta(hours=self._s.window_hours)
        stories = {s.id: s for s in await repos.stories.recent(since, self._s.max_open_stories)}
        views = []
        for story in stories.values():
            topic = st.Topic.from_dict(story.topic)
            if topic.event is not report.topic.event:
                continue
            read = [self._report(story, e) for e in story.reports if e["role"] != REJECTED]
            lead = next(e for e in story.reports if e["article_id"] == story.lead_article_id)
            views.append(
                st.StoryView(
                    story_id=story.id,
                    topic=topic,
                    at=max((r.at for r in read), default=self._report(story, lead).at),
                    head=self._report(story, lead).head,
                    facts=tuple(f for r in read for f in r.facts),
                )
            )
        found = st.best_story(report, views, self._s, named=named)
        return stories[found] if found is not None else None

    def _contradictions(
        self, story: StoryCluster, article: Article, report: st.Report
    ) -> list[dict[str, Any]]:
        found = []
        for entry in story.reports:
            if entry["article_id"] == article.id or entry["role"] == REJECTED:
                continue
            for item in self._comparer.compare(
                self._report(story, entry), report, article.market or story.market
            ):
                found.append(
                    {**item.as_dict(), "a_article": entry["article_id"], "b_article": article.id}
                )
        return found

    def _new(self, story: StoryCluster, report: st.Report) -> bool:
        """Worth an update of the story's published post."""
        told = [self._report(story, e) for e in self._agreeing(story)]
        if report.official and not any(r.official for r in told):
            return True
        if report.head and not any(r.head for r in told):
            return True  # the first figure
        shown = (StoryRole.LEAD.value, StoryRole.UPDATE.value)
        posted = [self._report(story, e) for e in story.reports if e["role"] in shown]
        market = self._cfg.markets.get(story.market)
        if report.topic.event is EventType.PRICE_MOVE and market is not None:
            step = market.price_move_min_percent
            return bool(posted) and all(st.bigger_move(report, r, step) for r in posted)
        return False

    # ---------------------------------------------------------------- before the AI
    async def attach_before_ai(
        self, repos: Repositories, ctx: RunContext, article: Article, text: str, names: list[str]
    ) -> StoryCluster | None:
        if not (self.enabled and self._s.attach_before_ai) or article.event_type is None:
            return None
        if (article.classification or {}).get("verdict") == "hold":
            return None  # sensitive wording: the AI and the owner look at it
        report = self._read(article, text, EventType(article.event_type), names)
        story = await self._find(repos, ctx, report, named=False)
        if story is None or story.contradictions:
            return None
        lead = await repos.articles.get(story.lead_article_id)
        if lead is None or lead.summary_id is None or lead.status not in ALIVE:
            return None
        if lead.status in WAITING and (lead.review_reason or "").startswith(WEAK):
            return None  # this report may make the better post
        if self._contradictions(story, article, report) or self._new(story, report):
            return None
        await self._join(repos, ctx, story, article, report, names, StoryRole.SUPPORT)
        await repos.articles.set_status(
            article, ArticleStatus.MERGED, ctx.now(), f"same story #{story.id} (before the AI)"
        )
        await self._evidence(repos, ctx, story, article, report)
        await self._rescore_lead(repos, story)
        return story

    # ---------------------------------------------------------------- after the guards
    async def place(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        draft: SummaryDraft,
        text: str,
        *,
        event: EventType,
        names: list[str],
        guard_passed: bool,
    ) -> Placement | None:
        if not self.enabled:
            return None
        report = self._read(article, text, event, names)
        story = await repos.stories.get(article.story_id)
        if story is not None:  # prepared once more: the same place
            role = StoryRole(article.story_role or StoryRole.LEAD.value)
            return self._placement(story, role, report, article)
        story = await self._find(repos, ctx, report, named=True)
        if story is None:
            return Placement(
                await self._open(repos, ctx, article, draft, report, names), StoryRole.LEAD, report
            )
        lead = await repos.articles.get(story.lead_article_id)
        contradictions = self._contradictions(story, article, report)
        waits_for_text = (
            lead is not None
            and lead.status in WAITING
            and (lead.review_reason or "").startswith(WEAK)
        )
        if refused(lead):
            role = StoryRole.SUPPORT  # the owner refused this news: another outlet changes nothing
        elif contradictions:
            role = StoryRole.CONTRADICTION
        elif lead is None or lead.status not in ALIVE or (waits_for_text and guard_passed):
            role = StoryRole.LEAD
        elif story.status == StoryStatus.PUBLISHED.value and self._new(story, report):
            role = StoryRole.UPDATE
        else:
            role = StoryRole.SUPPORT
        await self._join(repos, ctx, story, article, report, names, role)
        if role is StoryRole.CONTRADICTION:
            story.contradictions = [*story.contradictions, *contradictions]
            await self._hold(repos, ctx, story, except_for=article.id)
            await ctx.event(repos, "warning", "story_contradiction", story=story.id, a=article.id)
        if role is StoryRole.LEAD:
            await self._new_lead(repos, ctx, story, article, draft.title, lead)
        return self._placement(story, role, report, article)

    def _placement(
        self, story: StoryCluster, role: StoryRole, report: st.Report, article: Article
    ) -> Placement:
        inherits = role in (StoryRole.LEAD, StoryRole.UPDATE)
        return Placement(
            story,
            role,
            report,
            self.contradicts(story, article) or (inherits and bool(story.contradictions)),
            list(story.sensitive or []) if inherits else [],
        )

    @staticmethod
    def contradicts(story: StoryCluster, article: Article) -> bool:
        return any(article.id in (c["a_article"], c["b_article"]) for c in story.contradictions)

    async def _open(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        draft: SummaryDraft,
        report: st.Report,
        names: list[str],
    ) -> StoryCluster:
        now = ctx.now()
        story = await repos.stories.add(
            StoryCluster(
                title=draft.title,
                market=article.market,
                event_type=report.topic.event.value,
                topic=report.topic.as_dict(),
                reports=[self._entry(article, report, names)],
                lead_article_id=article.id,
                independent_sources=1,
                official_confirmation=report.official,
                contradictions=[],
                sensitive=[],
                status=StoryStatus.OPEN.value,
                first_seen=now,
                last_updated=now,
            )
        )
        article.story_id, article.story_role = story.id, StoryRole.LEAD.value
        return story

    async def _join(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        report: st.Report,
        names: list[str],
        role: StoryRole,
    ) -> None:
        entry = {**self._entry(article, report, names), "role": role.value}
        story.reports = [*story.reports, entry]
        story.last_updated = ctx.now()
        article.story_id, article.story_role = story.id, role.value
        self._recount(story)
        await ctx.event(
            repos,
            "info",
            "story_join",
            story=story.id,
            article=article.id,
            role=role.value,
            independent=story.independent_sources,
        )

    def _recount(self, story: StoryCluster) -> None:
        agreeing = [self._report(story, e) for e in self._agreeing(story)]
        story.independent_sources = st.independent(agreeing, self._s)
        story.official_confirmation = any(r.official for r in agreeing)

    async def _new_lead(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        title: str,
        old: Article | None,
    ) -> None:
        if old is not None and old.id != article.id:
            self._set_role(story, old, StoryRole.SUPPORT.value)
            if old.status in WAITING:
                await repos.articles.set_status(
                    old, ArticleStatus.MERGED, ctx.now(), f"#{article.id} tells it better"
                )
        story.lead_article_id = article.id
        story.title = title

    @staticmethod
    def _set_role(story: StoryCluster, article: Article, role: str) -> None:
        story.reports = [
            {**e, "role": role} if e["article_id"] == article.id else e for e in story.reports
        ]
        article.story_role = role

    async def _hold(
        self, repos: Repositories, ctx: RunContext, story: StoryCluster, *, except_for: int
    ) -> None:
        """Sources disagree before the post went out: whatever is on its way waits too."""
        for entry in story.reports:
            other = await repos.articles.get(int(entry["article_id"]))
            if other is None or other.id == except_for:
                continue
            if other.status == ArticleStatus.QUEUED.value:
                other.approved_by = other.approved_at = None  # approved without knowing this
                other.review_reason = "contradiction"
                await repos.articles.set_status(
                    other, ArticleStatus.PENDING_REVIEW, ctx.now(), "contradiction"
                )
            elif other.status in WAITING:
                if other.review_reason != "guard_failed":
                    other.review_reason = "contradiction"
            else:
                continue
            self._rescore(other, story)
            mark_changed(other)

    # ---------------------------------------------------------------- confidence
    def confidence(
        self, article: Article, guard_state: str, placement: Placement | None
    ) -> scoring.Score:
        source = self._cfg.source(article.source_id)
        inputs: dict[str, Any] = {}
        if placement is not None:
            alone = placement.role is StoryRole.CONTRADICTION
            inputs = {
                "independent_sources": 1 if alone else placement.story.independent_sources,
                "official_confirmation": not alone and placement.story.official_confirmation,
                "contradicted": placement.contradicted,
                "unverifiable": placement.report.unverifiable,
            }
        return scoring.confidence(
            reliability=source.reliability_score if source else 50,
            official=source is not None and source.is_official,
            guard_state=guard_state,
            cfg=self._cfg.pipeline.scoring,
            **inputs,
        )

    def _rescore(self, article: Article, story: StoryCluster) -> None:
        stored = (article.scores or {}).get("confidence")
        if not stored or article.status in SENT:
            return  # what was published stays as it was published
        source = self._cfg.source(article.source_id)
        alone = article.story_role == StoryRole.CONTRADICTION.value
        conf = scoring.confidence(
            reliability=source.reliability_score if source else 50,
            official=source is not None and source.is_official,
            guard_state=str(stored.get("guard_state") or "passed"),
            cfg=self._cfg.pipeline.scoring,
            independent_sources=1 if alone else story.independent_sources,
            official_confirmation=not alone and story.official_confirmation,
            contradicted=self.contradicts(story, article),
            unverifiable=bool(stored.get("unverifiable")),
        )
        article.confidence_score = conf.value
        article.scores = {**(article.scores or {}), "confidence": conf.as_dict()}

    async def _rescore_lead(self, repos: Repositories, story: StoryCluster) -> None:
        lead = await repos.articles.get(story.lead_article_id)
        if lead is not None:
            self._rescore(lead, story)

    # ---------------------------------------------------------------- after the route
    async def after_route(
        self,
        repos: Repositories,
        ctx: RunContext,
        placement: Placement,
        article: Article,
        draft: SummaryDraft,
        *,
        sensitive: list[str],
        guard_passed: bool,
    ) -> None:
        story, report = placement.story, placement.report
        story.sensitive = list(dict.fromkeys([*(story.sensitive or []), *sensitive]))
        if placement.role is StoryRole.SUPPORT:
            await self._rescore_lead(repos, story)
        if guard_passed:
            await self._claims(repos, ctx, story, article, report, draft)
        await self._evidence(repos, ctx, story, article, report)

    async def _claims(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        report: st.Report,
        draft: SummaryDraft,
    ) -> None:
        now = ctx.now()
        await repos.claims.forget(story.id, article.id)  # prepared once more: the new draft's
        for item in draft.claims[:MAX_CLAIMS]:
            text = item.evidence.strip()
            claim = await repos.claims.add(
                Claim(
                    story_id=story.id,
                    article_id=article.id,
                    text=item.text[:1000],
                    evidence=text[:2000],
                    status=st.UNVERIFIED,
                    origins=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            if not text:
                continue
            await self._add(repos, ctx, claim, article, report, "supports", text)
            said = self._evidence_report(article, text, report)
            for entry in self._agreeing(story):
                other = self._report(story, entry)
                if entry["article_id"] != article.id and st.supports(said, other):
                    await self._add_entry(repos, ctx, claim, entry, "supports")
            await self._judge(repos, ctx, story, claim, report.unverifiable)

    def _evidence_report(self, article: Article, text: str, report: st.Report) -> st.Report:
        return self._reader.read(
            text,
            article.language,
            event=report.topic.event,
            source=report.source,
            owner_group="",
            reliability=report.reliability,
            official=False,
            at=report.at,
        )

    async def _evidence(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        report: st.Report,
    ) -> None:
        """What the new report means for the story's earlier claims."""
        for claim in await repos.claims.for_story(story.id):
            if claim.article_id == article.id or not claim.evidence:
                continue
            author = await repos.articles.get(claim.article_id)
            if author is None:
                continue
            if report.denial:
                stance = "denies"
            elif st.supports(self._evidence_report(author, claim.evidence, report), report):
                stance = "supports"
            else:
                continue
            if await self._add(repos, ctx, claim, article, report, stance, report.text[:400]):
                await self._judge(repos, ctx, story, claim, report.unverifiable)

    async def _add(
        self,
        repos: Repositories,
        ctx: RunContext,
        claim: Claim,
        article: Article,
        report: st.Report,
        stance: str,
        excerpt: str,
    ) -> bool:
        return await repos.claims.add_evidence(
            Evidence(
                claim_id=claim.id,
                article_id=article.id,
                source_id=article.source_id,
                owner_group=report.owner_group,
                stance=stance,
                excerpt=excerpt[:2000],
                created_at=ctx.now(),
            )
        )

    async def _add_entry(
        self,
        repos: Repositories,
        ctx: RunContext,
        claim: Claim,
        entry: dict[str, Any],
        stance: str,
    ) -> None:
        await repos.claims.add_evidence(
            Evidence(
                claim_id=claim.id,
                article_id=int(entry["article_id"]),
                source_id=str(entry["source_id"]),
                owner_group=str(entry["owner_group"]),
                stance=stance,
                excerpt=truncate(str(entry["text"]), 400),
                created_at=ctx.now(),
            )
        )

    async def _judge(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        claim: Claim,
        unverifiable: bool,
    ) -> None:
        rows = await repos.claims.evidence(claim.id)
        entries = {int(e["article_id"]): e for e in story.reports}
        backing = [
            self._report(story, entries[r.article_id])
            for r in rows
            if r.stance == "supports" and r.article_id in entries
        ]
        denied = any(
            r.stance == "denies" and entries.get(r.article_id, {}).get("official") for r in rows
        )
        claim.origins = st.independent(backing, self._s) if backing else 0
        claim.status = st.claim_status(
            claim.origins, denied=denied, has_evidence=bool(backing), unverifiable=unverifiable
        )
        claim.updated_at = ctx.now()

    # ---------------------------------------------------------------- the owner's answer
    async def rejected(self, repos: Repositories, ctx: RunContext, article: Article) -> None:
        """The owner refused a report: it no longer contradicts or supports anything. When it was
        the lead and another version waits, that one becomes the lead."""
        story = await repos.stories.get(article.story_id)
        if story is None:
            return
        self._set_role(story, article, REJECTED)
        story.contradictions = [
            c for c in story.contradictions if article.id not in (c["a_article"], c["b_article"])
        ]
        others = [
            other
            for e in story.reports
            if e["role"] == StoryRole.CONTRADICTION.value
            and (other := await repos.articles.get(int(e["article_id"]))) is not None
            and other.status in ALIVE
        ]
        if story.lead_article_id == article.id and others:
            self._set_role(story, others[0], StoryRole.LEAD.value)
            story.lead_article_id = others[0].id
            for other in others[1:]:  # they told the same as the new lead
                if not self.contradicts(story, other) and other.status in WAITING:
                    self._set_role(story, other, StoryRole.SUPPORT.value)
                    await repos.articles.set_status(
                        other, ArticleStatus.MERGED, ctx.now(), f"same story #{story.id}"
                    )
        self._recount(story)
        for entry in story.reports:
            other = await repos.articles.get(int(entry["article_id"]))
            if other is not None and other.id != article.id and other.status in WAITING:
                if other.review_reason == "contradiction" and not self.contradicts(story, other):
                    other.review_reason = "contradiction_settled"
                self._rescore(other, story)
                mark_changed(other)


def mark_changed(article: Article) -> None:
    """Its open review card no longer shows the whole truth: a new one is sent."""
    article.scores = {**(article.scores or {}), "story_changed": True}
