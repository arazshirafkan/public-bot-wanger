"""STORIES: one event in several outlets = one post, with every independent source behind it.

Called by the AI stage:
- ``merge_repeat`` (before the AI, English sources): a plain repeat of a story whose first report
  already has its text is merged without an AI request;
- ``place`` (after the base text and its checks): finds or opens the story and decides the role:
  lead (its post is the story's), support (merged, raises the confidence), update (something new: a
  reply to the story's post) or contradiction (a human decides; a lead that is not out yet waits
  too). The system never picks a side.

Nothing here makes news more certain: a rumour repeated by ten outlets stays a rumour.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article, BaseTextRow, Story, StoryClaim
from wanger_gaming.domain import scoring
from wanger_gaming.domain import stories as st
from wanger_gaming.domain.base_text import BaseDraft, Certainty
from wanger_gaming.domain.enums import ArticleStatus
from wanger_gaming.domain.names import has_name, known_names
from wanger_gaming.domain.normalize import url_policy
from wanger_gaming.domain.stories import StoryRole
from wanger_gaming.domain.text import normalize_for_match, truncate
from wanger_gaming.domain.urls import clean_link
from wanger_gaming.services.context import RunContext

#: the kinds of names that can hold a story together (a platform or a big company cannot)
ANCHORS = frozenset({"game", "series", "studio", "product", "person", "publisher"})
TEXT_CHARS = 1500
WAITING = frozenset({ArticleStatus.PENDING_REVIEW.value, ArticleStatus.HELD.value})
ALIVE = WAITING | {
    ArticleStatus.QUEUED.value,
    ArticleStatus.PUBLISHED.value,
    ArticleStatus.PREVIEWED.value,
    ArticleStatus.UNCERTAIN.value,
}
#: a lead that waits only because of its own text: a clean report may take its place
REPLACEABLE = ("guard_failed", "insufficient_information", "low_confidence")
#: one outlet reports these again and again under one headline: each is its own news
SERIAL = frozenset({"update_patch", "sale", "free_game", "dlc"})
#: set by /split: this item never joins another story
SPLIT = "split"

Entry = dict[str, Any]


@dataclass(slots=True)
class Placement:
    story: Story
    role: StoryRole
    #: why a human must look, although the item itself may be fine
    notes: list[str] = field(default_factory=list)


def entry_of(story: Story | None, article_id: int) -> Entry | None:
    return (
        next((r for r in story.reports if r["article_id"] == article_id), None) if story else None
    )


def sides(contradiction: Mapping[str, Any]) -> tuple[int, int]:
    return int(contradiction["a"]["article_id"]), int(contradiction["b"]["article_id"])


def lead_confidence(
    config: AppConfig, article: Article, story: Story | None, guard_state: str
) -> scoring.Score:
    """The confidence of one item with what its story knows."""
    source = config.source(article.source_id)
    return scoring.confidence(
        reliability=source.reliability_score if source else 50,
        official_source=source is not None and source.official,
        guard_state=guard_state,
        certainty=Certainty(article.certainty or Certainty.REPORT.value),
        cfg=config.pipeline.scoring,
        independent=story.independent_sources if story else 1,
        confirmed=bool(story and story.confirmed),
        contradicted=bool(StoryService.disputes_of(article, story)),
    )


class StoryService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._s = config.pipeline.stories
        press = [s.name for s in config.sources.sources if not s.official]
        self._outlets = list(dict.fromkeys([*press, *self._s.cited_outlets]))

    # ---------------------------------------------------------------- entries
    def _name(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        return source.name if source else article.source_id

    def _entry(self, article: Article, role: StoryRole, **stated: Any) -> Entry:
        source = self._cfg.source(article.source_id)
        name = self._name(article)
        full = f"{article.title_original}\n{article.description_original}"
        cites = st.cited_outlets(full, [o for o in self._outlets if o != name])
        return {
            "article_id": article.id,
            "source": name,
            "group": (source.owner_group or source.id) if source else article.source_id,
            "official": source is not None and source.official,
            "url": clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            "at": article.effective_at.isoformat(),
            "role": role.value,
            "cites": cites,
            **stated,
        }

    def _view(self, entry: Mapping[str, Any], story_id: int = 0) -> st.View:
        title, text = str(entry["title"]), str(entry["text"])
        return st.View(
            game=str(entry.get("game") or ""),
            names=frozenset(entry.get("names") or ()),
            title=title,
            title_words=st.content_words(title),
            words=st.content_words(f"{title} {text}"),
            family=st.family(entry.get("event")),
            at=datetime.fromisoformat(str(entry["at"])),
            story_id=story_id,
        )

    async def _open_stories(self, repos: Repositories, at: datetime) -> list[Story]:
        since = at - timedelta(hours=self._s.window_hours)
        return await repos.stories.open_since(since, self._s.max_open)

    # ---------------------------------------------------------------- before the AI
    async def merge_repeat(self, repos: Repositories, ctx: RunContext, article: Article) -> bool:
        """True: merged. Only what is certainly nothing new, sensitive or doubtful."""
        text = f"{article.title_original}\n{article.description_original}"
        reason = str((article.classification or {}).get("reason") or "")
        if (
            not (self._s.enabled and self._s.merge_before_ai)
            or article.language != "en"
            or article.story_role == SPLIT
            or reason.startswith("sensitive:")
            or st.NEWS_HINTS.search(text)
        ):
            return False
        known = {s.id: s for s in await self._open_stories(repos, article.effective_at)}
        views = []
        for story in known.values():
            if any(r["source"] == self._name(article) for r in story.reports):
                continue  # an outlet that writes again has something to add
            for report in story.reports:
                anchors = {n for n in report.get("names") or () if has_name(n, text)}
                if anchors:
                    views.append((self._view(report, story.id), anchors))
        entry = self._entry(
            article,
            StoryRole.SUPPORT,
            event=article.event_type,
            game="",
            names=[],
            title=article.title_original,
            text=truncate(article.description_original, TEXT_CHARS),
            rumor=False,
            denial=False,
            sensitive=[],
            figures={},
            platforms=[],
            release=None,
        )
        best: st.Match | None = None
        for view, anchors in views:
            mine = self._view({**entry, "names": sorted(anchors)})
            found = st.compare(mine, view, self._s, strict=True)
            if found is not None and (best is None or found.strength > best.strength):
                best = found
                entry["names"] = sorted(anchors)
        if best is None:
            return False
        story = known[best.story_id]
        lead = await repos.articles.get(story.lead_article_id)
        if lead is None or lead.status not in ALIVE or lead.base_text_id is None:
            return False
        if lead.certainty == Certainty.RUMOR.value or (lead.review_reason or "").startswith(
            REPLACEABLE
        ):
            return False  # its own text may be the better one
        told = " ".join(f"{r['title']}\n{r['text']}" for r in story.reports)
        new_platforms = set(article.platforms or ()) - set(lead.platforms or ())
        if new_platforms or st.facts(text) - st.facts(told):
            return False  # perhaps an update or a contradiction: the AI must read it
        await self._join(repos, ctx, story, article, entry)
        await self._claims(repos, ctx, story, entry, None)
        await self._merge(repos, ctx, story, article)
        return True

    # ---------------------------------------------------------------- after the AI
    async def place(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        base: BaseTextRow,
        draft: BaseDraft,
        *,
        figures: Mapping[str, Any],
        sensitive: Sequence[str],
        guard_passed: bool,
    ) -> Placement | None:
        if not self._s.enabled:
            return None
        names = [n.name for n in draft.names if n.kind in ANCHORS and has_name(n.name, draft.text)]
        names += known_names(self._cfg.gaming, article.franchises, ())
        game = st.game_key(base.game, self._s.game_aliases)
        new = self._entry(
            article,
            StoryRole.LEAD,
            event=article.event_type,
            game=game,
            names=sorted(
                {k for n in names if len(k := normalize_for_match(n)) >= 3} | {game} - {""}
            ),
            title=base.title,
            text=truncate(base.summary, TEXT_CHARS),
            rumor=article.certainty == Certainty.RUMOR.value,
            denial=bool(st.DENIAL.search(draft.text)),
            sensitive=list(sensitive),
            figures=dict(figures),
            platforms=list(base.platforms or []),
            release=base.release,
        )
        story = None
        if article.story_role != SPLIT:
            known = {s.id: s for s in await self._open_stories(repos, article.effective_at)}
            views = [
                self._view(r, s.id)
                for s in known.values()
                for r in s.reports
                if not (new["event"] in SERIAL and r["source"] == new["source"])
            ]
            found = st.best_match(self._view(new), views, self._s)
            story = known[found.story_id] if found else None
        if story is None:
            story = await self._open(repos, article, base, new)
            placement = Placement(story, StoryRole.LEAD)
        else:
            placement = await self._role(repos, ctx, story, article, new, guard_passed)
            new["role"] = placement.role.value
            await self._join(repos, ctx, story, article, new)
        await self._claims(repos, ctx, story, new, draft)
        if placement.role is StoryRole.SUPPORT:
            await self._merge(repos, ctx, story, article)
        return placement

    async def _open(
        self, repos: Repositories, article: Article, base: BaseTextRow, entry: Entry
    ) -> Story:
        story = await repos.stories.add(
            Story(
                title=base.title,
                game=base.game,
                game_key=entry["game"],
                lead_article_id=article.id,
                independent_sources=1,
                confirmed=entry["official"] and not entry["rumor"],
                reports=[entry],
                contradictions=[],
                first_at=article.effective_at,
                last_at=article.effective_at,
                archived=False,
            )
        )
        article.story_id, article.story_role = story.id, StoryRole.LEAD.value
        return story

    async def _role(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: Story,
        article: Article,
        new: Entry,
        guard_passed: bool,
    ) -> Placement:
        known = [r for r in story.reports if r["article_id"] != article.id]
        lead = await repos.articles.get(story.lead_article_id)
        found = st.against_story(known, new, self._s.figure_tolerance)
        conflicts = [d for d in found if not d.is_change]
        if conflicts:
            story.contradictions = [*story.contradictions, *(d.as_dict() for d in conflicts)]
            await self._hold_lead(repos, ctx, story, lead)
            return Placement(story, StoryRole.CONTRADICTION, ["contradiction"])

        rumored = all(r.get("rumor") for r in known)
        firm = bool(new["official"]) and not new["rumor"]
        notes = ["known_rumor"] if rumored and not new["rumor"] and not firm else []
        if lead is None or lead.status not in ALIVE:
            if lead is not None and lead.status == ArticleStatus.REJECTED.value:
                notes.append("story_rejected")
            return await self._lead(repos, ctx, story, article, new, None, notes)
        waiting = lead.status in WAITING
        weak = waiting and (lead.review_reason or "").startswith(REPLACEABLE) and guard_passed
        if weak or (waiting and rumored and firm):
            return await self._lead(repos, ctx, story, article, new, lead, notes)
        reason = next((f"changed:{d.kind}" for d in found), "") or st.news_in(known, new)
        extra = set(new["sensitive"]) - {s for r in known for s in r.get("sensitive") or ()}
        if reason or (extra and not waiting):  # never hide what a human should see
            await ctx.event(
                repos,
                "info",
                "story_update",
                story=story.id,
                article=article.id,
                reason=reason or "sensitive",
            )
            return Placement(story, StoryRole.UPDATE, notes)
        return Placement(story, StoryRole.SUPPORT)

    async def _lead(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: Story,
        article: Article,
        new: Entry,
        old: Article | None,
        notes: list[str],
    ) -> Placement:
        """This report takes the story over; an old lead that still waited is merged."""
        previous = story.lead_article_id
        story.lead_article_id, story.title = article.id, str(new["title"])
        story.reports = [
            {**r, "role": StoryRole.SUPPORT.value} if r["article_id"] == previous else r
            for r in story.reports
        ]
        if old is not None:
            old.story_role = StoryRole.SUPPORT.value
            await repos.articles.set_status(
                old, ArticleStatus.MERGED, ctx.now(), f"replaced by #{article.id}"
            )
        return Placement(story, StoryRole.LEAD, notes)

    async def _hold_lead(
        self, repos: Repositories, ctx: RunContext, story: Story, lead: Article | None
    ) -> None:
        """Not out in any language yet: the lead waits for a human too."""
        if lead is None:
            return
        if lead.status == ArticleStatus.QUEUED.value and await repos.deliveries.withdraw(lead.id):
            lead.review_reason = "contradiction"
            await repos.releases.forget(lead.id)
            await repos.articles.set_status(
                lead, ArticleStatus.PENDING_REVIEW, ctx.now(), "contradiction"
            )
        self._rescore(lead, story)

    # ---------------------------------------------------------------- joining
    async def _join(
        self, repos: Repositories, ctx: RunContext, story: Story, article: Article, entry: Entry
    ) -> None:
        story.reports = [*(r for r in story.reports if r["article_id"] != article.id), entry]
        story.last_at = max(story.last_at, article.effective_at)
        if entry["game"] and not story.game_key:
            story.game_key = entry["game"]
        article.story_id, article.story_role = story.id, str(entry["role"])
        self.recount(story)
        lead = await repos.articles.get(story.lead_article_id)
        if lead is not None and lead.id != article.id:
            self._rescore(lead, story)
        await ctx.event(
            repos,
            "info",
            "story_join",
            story=story.id,
            article=article.id,
            role=entry["role"],
            independent=story.independent_sources,
        )

    def recount(self, story: Story) -> None:
        """Reports that agree and are no rumours; a rumour confirms nothing."""
        firm = [
            r
            for r in story.reports
            if not r.get("rumor") and r.get("role") != StoryRole.CONTRADICTION.value
        ]
        story.independent_sources = max(1, len(st.origins(firm, self._s.copied_text_jaccard)))
        story.confirmed = any(r.get("official") for r in firm)

    def _rescore(self, article: Article, story: Story) -> None:
        stored = (article.scores or {}).get("confidence") or {}
        if article.status not in WAITING | {ArticleStatus.QUEUED.value} or not stored:
            return
        score = lead_confidence(self._cfg, article, story, str(stored.get("guard_state")))
        article.confidence_score = score.value
        article.scores = {**(article.scores or {}), "confidence": score.as_dict()}

    async def _merge(
        self, repos: Repositories, ctx: RunContext, story: Story, article: Article
    ) -> None:
        ctx.count("merged")
        await repos.articles.set_status(
            article, ArticleStatus.MERGED, ctx.now(), f"story #{story.id}"
        )

    # ---------------------------------------------------------------- claims and evidence
    async def _claims(
        self,
        repos: Repositories,
        ctx: RunContext,
        story: Story,
        entry: Entry,
        draft: BaseDraft | None,
    ) -> None:
        now, article_id = ctx.now(), int(entry["article_id"])
        text = f"{entry['title']}\n{entry['text']}"
        by_id = {int(r["article_id"]): r for r in story.reports}
        for claim in await repos.stories.claims(story.id):  # the earlier ones
            owner = by_id.get(claim.article_id, {})
            if entry["denial"] and entry["official"] and owner.get("rumor"):
                await repos.stories.add_evidence(claim.id, article_id, "denies", text, now)
                claim.status = st.DENIED
            elif claim.status != st.DENIED and st.supports(claim.text, text):
                await repos.stories.add_evidence(claim.id, article_id, "supports", text, now)
                await self._count(repos, story, claim, by_id)
            claim.updated_at = now
        if draft is None or entry["role"] == StoryRole.SUPPORT.value:
            return  # it repeats the story's claims
        for stated in draft.claims[:5]:
            claim = await repos.stories.add_claim(
                StoryClaim(
                    story_id=story.id,
                    article_id=article_id,
                    text=stated.text[:1000],
                    status=st.UNVERIFIED,
                    origins=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            if stated.evidence.strip():
                await repos.stories.add_evidence(
                    claim.id, article_id, "supports", stated.evidence, now
                )
            for other in story.reports:
                said = f"{other['title']}\n{other['text']}"
                if other["article_id"] != article_id and st.supports(stated.text, said):
                    other_id = int(other["article_id"])
                    await repos.stories.add_evidence(claim.id, other_id, "supports", said, now)
            await self._count(repos, story, claim, by_id)

    async def _count(
        self,
        repos: Repositories,
        story: Story,
        claim: StoryClaim,
        by_id: Mapping[int, Mapping[str, Any]],
    ) -> None:
        rows = [e for e in await repos.stories.evidence(claim.id) if e.stance == "supports"]
        backing = [by_id[e.article_id] for e in rows if e.article_id in by_id]
        firm = [r for r in backing if not r.get("rumor")]
        claim.origins = len(st.origins(firm or backing, self._s.copied_text_jaccard)) or 1
        claim.status = st.claim_status(
            origins_supporting=claim.origins,
            denied=False,
            rumor=not firm,
            evidence=bool(rows),
        )

    # ---------------------------------------------------------------- /split
    async def split(self, repos: Repositories, ctx: RunContext, article: Article) -> bool:
        """Take an item out of a story it does not belong to. False: it is the story's only item
        or its lead."""
        story = await repos.stories.get(article.story_id)
        if story is None or story.lead_article_id == article.id:
            return False
        story.reports = [r for r in story.reports if r["article_id"] != article.id]
        await repos.stories.drop_article(article.id)
        await self._withdraw_doubt(repos, story, article.id)
        article.story_id, article.story_role = None, SPLIT
        return True

    async def _withdraw_doubt(self, repos: Repositories, story: Story, article_id: int) -> None:
        story.contradictions = [c for c in story.contradictions if article_id not in sides(c)]
        self.recount(story)
        lead = await repos.articles.get(story.lead_article_id)
        if lead is not None:
            self._rescore(lead, story)

    async def rejected(self, repos: Repositories, article: Article) -> None:
        """A human turned this report down: what it says no longer contradicts the others."""
        story = await repos.stories.get(article.story_id)
        if story is not None and article.story_role == StoryRole.CONTRADICTION.value:
            await self._withdraw_doubt(repos, story, article.id)

    # ---------------------------------------------------------------- for the post
    @staticmethod
    def disputes_of(article: Article, story: Story | None) -> list[dict[str, Any]]:
        """What this item's readers must know: the sources disagree about it."""
        if story is None:
            return []
        lead = story.lead_article_id == article.id
        return [c for c in story.contradictions if lead or article.id in sides(c)]

    def sources_of(self, article: Article, story: Story | None) -> list[tuple[str, str]]:
        """(name, link): the item's own source first, then independent ones that say the same."""
        own = entry_of(story, article.id)
        if story is None or own is None:
            return []
        shown = [own]
        for report in story.reports:
            agrees = report["role"] in (StoryRole.LEAD.value, StoryRole.SUPPORT.value)
            if report is own or not agrees or bool(report.get("rumor")) != bool(own.get("rumor")):
                continue
            if own["role"] != StoryRole.LEAD.value:  # an update says more than the older reports
                break
            if len(st.origins([*shown, report], self._s.copied_text_jaccard)) > len(shown):
                shown.append(report)
            if len(shown) >= self._s.max_sources_shown:
                break
        return [(str(r["source"]), str(r["url"])) for r in shown]
