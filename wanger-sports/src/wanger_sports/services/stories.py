"""STORIES (Phase 3): every prepared report finds (or opens) its story — spec C2/C6.

Called by the AI stage:
- ``attach_before_ai``: a report that clearly joins a story whose lead already has a checked
  Persian summary, and that hints at nothing new (no "official", "fee", "ruled out" …, no
  different score), is merged WITHOUT an AI call: it only raises the story's confidence;
- ``place`` (after the AI and the guard, before routing): the story, the report's role
  (lead / support / update / contradiction), the number of independent sources, an official
  confirmation and the contradictions (never resolved: a human sees both sides);
- ``after_route``: claims + evidence, transfer / injury / suspension records, the timeline,
  and the lead's confidence recomputed with the new number of independent sources.

Matching is deterministic and conservative (domain/stories.py). SQL stays in the repositories.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import Article, Claim, StoryCluster
from wanger_sports.domain import scoring
from wanger_sports.domain import stories as st
from wanger_sports.domain.enums import (
    PUBLISHED_LIKE,
    ArticleStatus,
    StoryRole,
    StoryStatus,
)
from wanger_sports.domain.summary import OFFICIAL_TRANSFER_TYPES, SummaryDraft
from wanger_sports.domain.text import normalize_for_match, truncate
from wanger_sports.services.context import RunContext

NAME_TYPES = frozenset({"player", "team", "coach", "person"})
REPORT_TEXT_CHARS = 800  # enough to tell an agency copy apart; never published
#: statuses where a lead's post is (or will be) the story's post
LEAD_ALIVE = frozenset(
    {
        ArticleStatus.QUEUED.value,
        ArticleStatus.HELD.value,
        ArticleStatus.PENDING_REVIEW.value,
        *(s.value for s in PUBLISHED_LIKE),
    }
)


@dataclass(slots=True)
class Placement:
    story: StoryCluster
    role: StoryRole
    independent: int = 1
    official: bool = False
    contradictions: list[dict[str, str]] = field(default_factory=list)
    lead: Article | None = None  # the story's lead (None when this report is the lead)

    @property
    def contradicted(self) -> bool:
        return bool(self.contradictions)


def _facts(entry: dict[str, Any]) -> st.Facts:
    f = entry.get("facts") or {}
    return st.Facts(
        article_id=int(entry.get("article_id") or 0),
        source_name=str(entry.get("source_name") or ""),
        scores=frozenset(f.get("scores") or ()),
        transfer_level=f.get("transfer_level"),
        fee=f.get("fee") or "",
        contract_length=f.get("contract_length") or "",
        expected_return=f.get("expected_return") or "",
        suspension_length=f.get("suspension_length") or "",
        denial=bool(f.get("denial")),
    )


def _merged_facts(entries: list[dict[str, Any]]) -> st.Facts:
    """What the story already knows (the first value of each field)."""
    out: dict[str, Any] = {"scores": set()}
    for e in entries:
        f = _facts(e)
        out["scores"] |= set(f.scores)
        for name in ("fee", "contract_length", "expected_return", "suspension_length"):
            if getattr(f, name) and not out.get(name):
                out[name] = getattr(f, name)
    return st.Facts(
        article_id=0,
        source_name="",
        scores=frozenset(out.pop("scores")),
        **{k: v for k, v in out.items()},
    )


class StoryService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._s = config.pipeline.stories
        self.rules = st.MatchRules(
            window_hours=self._s.window_hours,
            min_shared_names=self._s.min_shared_names,
            min_title_jaccard=self._s.min_title_jaccard,
            min_title_jaccard_with_one_name=self._s.min_title_jaccard_with_one_name,
        )
        #: before the AI the event family is unknown: demand more
        self.strict = st.MatchRules(
            window_hours=self._s.window_hours,
            min_shared_names=max(2, self._s.min_shared_names),
            min_title_jaccard=max(0.6, self._s.min_title_jaccard),
            min_title_jaccard_with_one_name=max(0.5, self._s.min_title_jaccard_with_one_name),
            min_title_jaccard_always=self._s.min_title_jaccard_before_ai,
        )

    @property
    def enabled(self) -> bool:
        return self._s.enabled

    # ------------------------------------------------------------------ helpers
    def _source(self, article: Article) -> tuple[str, str, int, bool]:
        src = self._cfg.source(article.source_id)
        if src is None:
            return article.source_id, article.source_id, 50, False
        primary = src.source_type in self._cfg.pipeline.scoring.primary_source_types
        return src.name, src.group, src.reliability_score, primary

    def _entry(
        self,
        article: Article,
        text: str,
        role: StoryRole,
        now: datetime,
        draft: SummaryDraft | None,
        family: str,
    ) -> dict[str, Any]:
        name, group, reliability, primary = self._source(article)
        facts: dict[str, Any] = {
            "scores": sorted(st.scores_in(text)) if family == "match" else [],
            "denial": bool(st.DENIAL.search(text)),
        }
        if draft is not None:
            if draft.transfer is not None:
                facts["transfer_level"] = draft.transfer.level
                facts["fee"] = draft.transfer.fee
                facts["contract_length"] = draft.transfer.contract_length
            if draft.injury is not None:
                facts["expected_return"] = draft.injury.expected_return
            if draft.suspension is not None:
                facts["suspension_length"] = draft.suspension.length
        return {
            "article_id": article.id,
            "source_id": article.source_id,
            "source_name": name,
            "owner_group": group,
            "reliability": reliability,
            "primary": primary,
            "role": role.value,
            "at": now.isoformat(),
            "text": truncate(text, REPORT_TEXT_CHARS),
            "facts": facts,
        }

    def _independent(self, entries: list[dict[str, Any]]) -> int:
        reports = [
            st.Report(
                article_id=int(e["article_id"]),
                source_id=str(e["source_id"]),
                owner_group=str(e["owner_group"]),
                reliability=int(e.get("reliability") or 50),
                primary=bool(e.get("primary")),
                text=str(e.get("text") or ""),
            )
            for e in entries
            if e.get("role") != StoryRole.CONTRADICTION.value
        ]
        if not reports:
            return 1
        return len(st.origins(reports, self._s.syndication_min_jaccard))

    @staticmethod
    def _official(entries: list[dict[str, Any]], family: str) -> bool:
        """An official source (club, league, federation, player) states it; for a transfer
        only when that source says the move is official (spec C6)."""
        for e in entries:
            if not e.get("primary") or e.get("role") == StoryRole.CONTRADICTION.value:
                continue
            facts = e.get("facts") or {}
            if facts.get("denial"):
                continue
            if family != "transfer" or facts.get("transfer_level") == "official":
                return True
        return False

    async def _views(self, repos: Repositories, now: datetime) -> list[st.StoryView]:
        since = now - timedelta(hours=self._s.window_hours)
        return [
            st.StoryView(
                story_id=s.id,
                sport=s.sport,
                family=s.family,
                names=frozenset(s.names or ()),
                words=frozenset(s.words or ()),
                player_key=s.player_key,
                last_updated=s.last_updated,
            )
            for s in await repos.stories.open_since(since, self._s.max_open_stories)
        ]

    # ------------------------------------------------------------------ before the AI
    async def attach_before_ai(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        text: str,
        names: list[list[str]],
    ) -> StoryCluster | None:
        """``names``: the glossary names found in the text, each with its spellings."""
        """Merge a plain repeat of a prepared story without an AI call (the story is returned)."""
        if not (self.enabled and self._s.attach_before_ai) or st.may_upgrade(text):
            return None
        now = ctx.now()
        groups = st.name_groups(names)
        cand = st.Candidate(
            sport=article.sport,
            family=None,
            groups=groups,
            names=frozenset(k for g in groups for k in g),
            words=frozenset(st.title_words(article.title_original)),
            player_key=None,
            at=article.effective_at,
        )
        found = st.match(cand, await self._views(repos, now), self.strict)
        if found is None:
            return None
        story = await repos.stories.get(found.story_id)
        lead = await repos.articles.get(story.lead_article_id) if story else None
        if story is None or lead is None or lead.summary_id is None:
            return None
        if lead.status not in LEAD_ALIVE:
            return None
        entry = self._entry(article, text, StoryRole.SUPPORT, now, None, story.family)
        known = _merged_facts(story.reports)
        new_scores = set(entry["facts"]["scores"])
        if known.scores and new_scores and not (known.scores & new_scores):
            return None  # a different score: the AI and the contradiction check decide
        if any(e["article_id"] == article.id for e in story.reports):
            return story
        await self._join(repos, ctx, story, article, entry, StoryRole.SUPPORT)
        article.story_id = story.id
        article.story_role = StoryRole.SUPPORT.value
        await repos.articles.set_status(
            article, ArticleStatus.MERGED, now, f"same story #{story.id} (before AI)"
        )
        await self._support_claims(repos, ctx, story, article, entry)
        await self._rescore_lead(repos, story)
        return story

    # ------------------------------------------------------------------ after the AI
    async def place(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        draft: SummaryDraft,
        text: str,
        spellings: dict[str, list[str]] | None = None,
    ) -> Placement | None:
        """``spellings``: entity original → the glossary's spellings of that name."""
        if not self.enabled:
            return None
        now = ctx.now()
        fam = st.family(draft.event_type)
        originals = [e.original for e in draft.entities if e.type in NAME_TYPES]
        groups = st.name_groups([[o, *(spellings or {}).get(o, [])] for o in originals])
        names = sorted({k for g in groups for k in g})
        pkey = st.player_key(draft.transfer.model_dump()) if draft.transfer else None
        cand = st.Candidate(
            sport=article.sport,
            family=fam,
            groups=groups,
            names=frozenset(names),
            words=frozenset(st.title_words(article.title_original)),
            player_key=pkey,
            at=article.effective_at,
        )
        found = st.match(cand, await self._views(repos, now), self.rules)
        story = await repos.stories.get(found.story_id) if found else None
        if story is not None:
            existing = next((e for e in story.reports if e["article_id"] == article.id), None)
            if existing is not None:  # a retry of the same report
                return Placement(
                    story,
                    StoryRole(existing["role"]),
                    story.independent_sources,
                    story.official_confirmation,
                    [],
                    await repos.articles.get(story.lead_article_id)
                    if story.lead_article_id != article.id
                    else None,
                )
        if story is None:
            return await self._open(repos, ctx, article, draft, text, fam, names, pkey)

        entry = self._entry(article, text, StoryRole.SUPPORT, now, draft, fam)
        new = _facts(entry)
        _, group, _, _ = self._source(article)
        found_contra: list[dict[str, str]] = []
        for other in story.reports:
            if other.get("owner_group") == group:
                continue  # one newsroom correcting itself is not a contradiction
            for c in st.contradictions(_facts(other), new):
                found_contra.append(c.as_dict())
        lead = await repos.articles.get(story.lead_article_id)
        if found_contra:
            role = StoryRole.CONTRADICTION
        elif story.status == StoryStatus.PUBLISHED.value and st.is_upgrade(
            story.transfer_level, new, _merged_facts(story.reports)
        ):
            role = StoryRole.UPDATE
        elif lead is None or lead.status not in LEAD_ALIVE:
            role = StoryRole.LEAD  # the old lead never made it: this report takes over
        else:
            role = StoryRole.SUPPORT
        entry["role"] = role.value
        await self._join(repos, ctx, story, article, entry, role)
        if found_contra:
            story.contradictions = [*story.contradictions, *found_contra]
            await self._hold_lead(repos, ctx, lead)
        if role is StoryRole.LEAD:
            if lead is not None and lead.id != article.id:
                story.timeline = [
                    *story.timeline,
                    {"at": now.isoformat(), "kind": "new_lead", "article": article.id},
                ]
            story.lead_article_id = article.id
            story.title = draft.title
            lead = None
        if draft.transfer is not None and role in (StoryRole.LEAD, StoryRole.UPDATE):
            story.transfer_level = draft.transfer.level
        story.names = sorted(set(story.names or ()) | st.name_keys(names))
        if pkey and not story.player_key:
            story.player_key = pkey
        article.story_id = story.id
        article.story_role = role.value
        return Placement(
            story,
            role,
            story.independent_sources,
            story.official_confirmation,
            found_contra,
            lead,
        )

    async def _open(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        draft: SummaryDraft,
        text: str,
        fam: str,
        names: list[str],
        pkey: str | None,
    ) -> Placement:
        now = ctx.now()
        entry = self._entry(article, text, StoryRole.LEAD, now, draft, fam)
        official = self._official([entry], fam)
        story = await repos.stories.add(
            StoryCluster(
                title=draft.title,
                sport=article.sport,
                competition=article.competition,
                event_type=draft.event_type,
                family=fam,
                teams=[e.original for e in draft.entities if e.type == "team"],
                players=[e.original for e in draft.entities if e.type == "player"],
                coaches=[e.original for e in draft.entities if e.type == "coach"],
                names=sorted(st.name_keys(names)),
                words=sorted(st.title_words(article.title_original)),
                player_key=pkey,
                independent_sources=1,
                reports=[entry],
                lead_article_id=article.id,
                transfer_level=draft.transfer.level if draft.transfer else None,
                official_confirmation=official,
                contradictions=[],
                timeline=[
                    {
                        "at": now.isoformat(),
                        "kind": "first_report",
                        "article": article.id,
                        "source": entry["source_name"],
                    }
                ],
                breaking=False,
                status=StoryStatus.OPEN.value,
                first_seen=now,
                last_updated=now,
            )
        )
        article.story_id = story.id
        article.story_role = StoryRole.LEAD.value
        return Placement(story, StoryRole.LEAD, 1, official, [], None)

    async def _join(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        entry: dict[str, Any],
        role: StoryRole,
    ) -> None:
        now = ctx.now()
        story.reports = [*story.reports, entry]
        story.independent_sources = self._independent(story.reports)
        story.official_confirmation = self._official(story.reports, story.family)
        story.last_updated = now
        story.timeline = [
            *story.timeline,
            {
                "at": now.isoformat(),
                "kind": role.value,
                "article": article.id,
                "source": entry["source_name"],
            },
        ]
        await ctx.event(
            repos,
            "info",
            "story_join",
            story=story.id,
            article=article.id,
            role=role.value,
            independent=story.independent_sources,
        )

    async def _hold_lead(self, repos: Repositories, ctx: RunContext, lead: Article | None) -> None:
        """A contradiction before the story's post went out: the lead waits for a human too."""
        if lead is None or lead.status != ArticleStatus.QUEUED.value:
            return
        lead.review_reason = "contradiction"
        await repos.articles.set_status(
            lead, ArticleStatus.PENDING_REVIEW, ctx.now(), "contradiction"
        )

    def confidence(
        self,
        article: Article,
        guard_state: str,
        placement: Placement | None,
        *,
        data_confirmed: bool = False,
        data_mismatch: bool = False,
    ) -> scoring.Score:
        """``data_confirmed``: the sports data states the same score (one more independent
        source); ``data_mismatch``: it states another one (a contradiction)."""
        source = self._cfg.source(article.source_id)
        return scoring.confidence(
            reliability=source.reliability_score if source else 50,
            source_type=source.source_type if source else None,
            guard_state=guard_state,
            cfg=self._cfg.pipeline.scoring,
            independent_sources=(placement.independent if placement else 1) + int(data_confirmed),
            official_confirmation=placement.official if placement else False,
            contradicted=data_mismatch
            or bool(placement and (placement.contradicted or placement.story.contradictions)),
        )

    async def _rescore_lead(self, repos: Repositories, story: StoryCluster) -> None:
        """More independent sources: the lead's post shows a higher confidence."""
        lead = await repos.articles.get(story.lead_article_id)
        if lead is None or lead.status in {s.value for s in PUBLISHED_LIKE}:
            return
        stored = (lead.scores or {}).get("confidence") or {}
        guard_state = str(stored.get("guard_state") or "passed")
        source = self._cfg.source(lead.source_id)
        conf = scoring.confidence(
            reliability=source.reliability_score if source else 50,
            source_type=source.source_type if source else None,
            guard_state=guard_state,
            cfg=self._cfg.pipeline.scoring,
            independent_sources=story.independent_sources,
            official_confirmation=story.official_confirmation,
            contradicted=bool(story.contradictions),
        )
        lead.confidence_score = conf.value
        lead.scores = {**(lead.scores or {}), "confidence": conf.as_dict()}
        story.confidence_score = conf.value

    # ------------------------------------------------------------------ after routing
    async def after_route(
        self,
        repos: Repositories,
        ctx: RunContext,
        placement: Placement,
        article: Article,
        draft: SummaryDraft,
        text: str,
        confidence: int,
        importance: int,
        breaking: bool,
    ) -> None:
        story = placement.story
        if placement.role in (StoryRole.LEAD, StoryRole.UPDATE):
            story.confidence_score = confidence
            story.importance_score = max(story.importance_score or 0, importance)
            story.breaking = story.breaking or breaking
        if placement.role is StoryRole.SUPPORT:
            await self._rescore_lead(repos, story)
        entry = next(e for e in story.reports if e["article_id"] == article.id)
        await self._claims(repos, ctx, story, article, draft, confidence)
        await self._support_claims(repos, ctx, story, article, entry)
        await self._records(repos, ctx, story, article, draft, confidence)

    async def _claims(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        draft: SummaryDraft,
        confidence: int,
    ) -> None:
        now = ctx.now()
        _, group, _, _ = self._source(article)
        others = [e for e in story.reports if e["article_id"] != article.id]
        for claim in draft.claims[:5]:
            evidence = claim.evidence.strip()
            supporting = {group} | {
                str(e["owner_group"])
                for e in others
                if evidence and st.supports(evidence, str(e.get("text") or ""))
            }
            row = await repos.claims.add(
                Claim(
                    story_id=story.id,
                    article_id=article.id,
                    text=claim.text[:1000],
                    evidence=evidence[:2000],
                    status=st.claim_status(
                        origins_supporting=len(supporting),
                        denied=False,
                        has_evidence=bool(evidence),
                    ),
                    confidence=confidence,
                    origins=len(supporting),
                    created_at=now,
                    updated_at=now,
                )
            )
            if evidence:
                await repos.claims.add_evidence(
                    claim_id=row.id,
                    article_id=article.id,
                    source_id=article.source_id,
                    owner_group=group,
                    stance="supports",
                    excerpt=evidence,
                    now=now,
                )

    async def _support_claims(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        entry: dict[str, Any],
    ) -> None:
        """The new report backs (or denies) the story's earlier claims."""
        now = ctx.now()
        text = str(entry.get("text") or "")
        denial = bool((entry.get("facts") or {}).get("denial"))
        for claim in await repos.claims.for_story(story.id):
            if claim.article_id == article.id or not claim.evidence:
                continue
            if denial:
                stance = "denies"
            elif st.supports(claim.evidence, text):
                stance = "supports"
            else:
                continue
            added = await repos.claims.add_evidence(
                claim_id=claim.id,
                article_id=article.id,
                source_id=str(entry["source_id"]),
                owner_group=str(entry["owner_group"]),
                stance=stance,
                excerpt=text[:400],
                now=now,
            )
            if not added:
                continue
            rows = await repos.claims.evidence(claim.id)
            groups = {r.owner_group for r in rows if r.stance == "supports"}
            denied_by_official = denial and bool(entry.get("primary"))
            claim.origins = len(groups)
            claim.status = st.claim_status(
                origins_supporting=len(groups), denied=denied_by_official, has_evidence=True
            )
            claim.updated_at = now

    async def _records(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: StoryCluster,
        article: Article,
        draft: SummaryDraft,
        confidence: int,
    ) -> None:
        now = ctx.now()
        t, inj, sus = draft.transfer, draft.injury, draft.suspension
        if t is not None and normalize_for_match(t.player):
            await repos.intel.transfer(
                story_id=story.id,
                article_id=article.id,
                player=t.player[:200],
                player_key=normalize_for_match(t.player)[:200],
                current_club=t.current_club[:200],
                potential_club=t.potential_club[:200],
                transfer_type=t.transfer_type,
                level=t.level,
                fee=t.fee[:200],
                contract_length=t.contract_length[:200],
                source_id=article.source_id,
                confidence=confidence,
                official_confirmation=story.official_confirmation,
                reported_at=now,
            )
        if inj is not None and normalize_for_match(inj.player):
            await repos.intel.injury(
                story_id=story.id,
                article_id=article.id,
                player=inj.player[:200],
                player_key=normalize_for_match(inj.player)[:200],
                injury=inj.injury[:300],
                body_part=inj.body_part[:100],
                severity=inj.severity,
                expected_return=inj.expected_return[:200],
                source_id=article.source_id,
                reported_at=now,
            )
        if sus is not None and normalize_for_match(sus.person):
            await repos.intel.suspension(
                story_id=story.id,
                article_id=article.id,
                person=sus.person[:200],
                person_key=normalize_for_match(sus.person)[:200],
                reason=sus.reason,
                length=sus.length[:200],
                source_id=article.source_id,
                reported_at=now,
            )


def lowered_transfer_type(transfer_type: str, level: str) -> str:
    """A type that claims the move is done is only kept with the level "official"."""
    if level == "official" or transfer_type not in OFFICIAL_TRANSFER_TYPES:
        return transfer_type
    return {"agreement": "agreement", "strong_report": "advanced_negotiation"}.get(level, "rumor")
