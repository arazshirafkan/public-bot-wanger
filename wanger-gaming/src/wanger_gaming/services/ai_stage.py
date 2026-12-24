"""AI stage: the checked English base text of each item → scores → where it goes.

Per batch of ``ai.articles_per_call`` items:
1. ``draft`` (one request): the structured English text;
2. guard layer 1 (deterministic, domain/guard.py) → layer 2 (one ``verify`` request) for what
   passed → ONE ``rewrite`` (+ verify) for any issue → still failing: a human;
3. the story of the report (services/stories.py): a repeat is merged, without a post of its own;
4. certainty by rules, importance and confidence, sensitivity → ``queued`` (its deliveries are
   opened, one per active language), ``pending_review`` or ``held``.

Quota gone or provider down: the jobs go back unchanged and the stage stops. An item that keeps
failing goes to a human after ``ai.max_attempts``. More important items are prepared first.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from wanger_gaming.ai.provider import AIError
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article, BaseTextRow, ProcessingJob
from wanger_gaming.domain import guard, scoring
from wanger_gaming.domain.base_text import KEPT_KINDS, BaseDraft, Certainty, certainty_of
from wanger_gaming.domain.editorial import route, sensitive_reasons
from wanger_gaming.domain.enums import (
    ALWAYS_SENSITIVE,
    ArticleStatus,
    EventType,
    JobStatus,
    Stage,
)
from wanger_gaming.domain.freshness import too_old
from wanger_gaming.domain.guard import GuardReport
from wanger_gaming.domain.names import PlatformNames, has_name, known_names
from wanger_gaming.domain.text import truncate
from wanger_gaming.services.budget import AICaller
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.editorial import (
    BREAKING_PRIORITY,
    mark_breaking,
    over_limit,
    verdict,
)
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.releases import record
from wanger_gaming.services.stories import StoryService, lead_confidence

log = logging.getLogger("wanger_gaming.ai")
RETRY_AFTER = timedelta(minutes=10)


@dataclass(slots=True)
class BaseReport:
    prepared: int = 0
    failed: int = 0
    expired: int = 0
    merged: int = 0  # plain repeats, without an AI request
    routed: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "prepared": self.prepared,
            "failed": self.failed,
            "expired": self.expired,
            "merged_before_ai": self.merged,
            "routed": dict(self.routed),
        }


@dataclass(slots=True)
class Item:
    job: ProcessingJob
    article: Article
    source: guard.Source  # exactly what the model saw
    draft: BaseDraft | None = None
    report: GuardReport = field(default_factory=GuardReport)
    rewritten: bool = False
    model: str | None = None
    prompt_version: str = ""
    failure: str = "no answer for this item"

    #: every event type the model has named for this item
    events: list[EventType] = field(default_factory=list)

    def take(self, draft: BaseDraft) -> BaseDraft:
        """A rewrite can fix the text, never take back that it is a rumour, an accusation or
        sensitive news."""
        old = self.draft
        if old is not None:
            draft = draft.model_copy(
                update={
                    "rumor": draft.rumor or old.rumor,
                    "accusation": draft.accusation or old.accusation,
                }
            )
        self.draft = draft
        self.events.append(draft.event)
        return draft

    @property
    def key(self) -> str:
        return str(self.article.id)

    @property
    def rules_reason(self) -> str:
        return str((self.article.classification or {}).get("reason") or "")

    @property
    def rumor(self) -> bool:
        """The rules or the model: one of them is enough, neither can take it back."""
        by_rules = self.rules_reason == "sensitive:rumor_leak"
        draft = self.draft
        by_ai = EventType.RUMOR_LEAK in self.events or (draft is not None and draft.rumor)
        return by_rules or by_ai or self.article.event_type == EventType.RUMOR_LEAK.value

    def data(self) -> dict[str, Any]:
        """What the model sees for this item (untrusted data)."""
        return {
            "id": self.key,
            "language": self.article.language,
            "is_rumor": self.rumor,
            "text": self.source.text,
        }


def source_text(article: Article, limit: int) -> str:
    body = article.content_original or article.description_original or ""
    if article.description_original and article.description_original not in body:
        body = f"{article.description_original}\n\n{body}"
    return truncate(f"{article.title_original}\n\n{body}".strip(), limit)


class BaseTextStage:
    def __init__(self, config: AppConfig, rules: Rules) -> None:
        self._cfg = config
        self._ai = config.pipeline.ai
        self._rules = rules
        self.platforms = PlatformNames(config.gaming)
        self.stories = StoryService(config)
        self._event_types = [e.value for e in EventType]

    async def run(
        self, repos: Repositories, ctx: RunContext, caller: AICaller, languages: Sequence[str]
    ) -> BaseReport:
        report = BaseReport()
        # after the first batch, leave room for one translation request and its check
        reserve = 2 if any(code != "en" for code in languages) else 0
        lease = timedelta(minutes=self._cfg.pipeline.locks.run_ttl_minutes)
        need = 2 if self._ai.verify else 1
        while caller.stopped is None and caller.left >= need:
            jobs = await repos.jobs.claim(
                Stage.AI, ctx.run_id, ctx.now(), lease, self._ai.articles_per_call
            )
            await repos.commit()
            if not jobs:
                break
            items = await self._items(repos, ctx, jobs, report)
            if items:
                await self._batch(repos, ctx, caller, items, languages, report)
                need = (2 if self._ai.verify else 1) + reserve
        return report

    async def _items(
        self, repos: Repositories, ctx: RunContext, jobs: list[ProcessingJob], report: BaseReport
    ) -> list[Item]:
        items: list[Item] = []
        for job in jobs:
            article = await repos.articles.get(job.article_id)
            now = ctx.now()
            if article is None or article.status != ArticleStatus.AI_PENDING.value:
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error="not ai_pending")
                continue
            if too_old(article.effective_at, now, self._cfg.pipeline.publish.max_article_age_hours):
                await repos.articles.set_status(
                    article, ArticleStatus.EXPIRED, now, "too old before the AI got to it"
                )
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error="expired")
                report.expired += 1
                continue
            if await self.stories.merge_repeat(repos, ctx, article):
                await repos.jobs.finish(job, JobStatus.DONE, now, details={"route": "merged"})
                report.merged += 1
                continue
            text = source_text(article, self._ai.max_input_chars_per_article)
            items.append(Item(job, article, guard.Source(text, self._rules[article.language])))
        await repos.commit()
        return items

    # ---------------------------------------------------------------- one batch
    async def _batch(
        self,
        repos: Repositories,
        ctx: RunContext,
        caller: AICaller,
        items: list[Item],
        languages: Sequence[str],
        report: BaseReport,
    ) -> None:
        answer = await self._draft(repos, ctx, caller, "draft", items)
        if isinstance(answer, AIError) and caller.stopped:
            now = ctx.now()
            for item in items:  # back to the queue untouched: no attempt is counted
                item.job.attempts = max(0, item.job.attempts - 1)
                await repos.jobs.finish(item.job, JobStatus.PENDING, now, retry_at=now)
            await repos.commit()
            return
        if isinstance(answer, AIError):
            for item in items:
                item.failure = f"{answer.status}: {str(answer)[:200]}"
        ready = [i for i in items if i.draft is not None]
        await self._verify(repos, ctx, caller, [i for i in ready if i.report.passed])
        failing = [i for i in ready if not i.report.passed]
        room = caller.left >= (2 if self._ai.verify else 1) and caller.stopped is None
        if failing and self._ai.rewrite_on_failure and room:
            fixed = await self._draft(repos, ctx, caller, "rewrite", failing)
            if not isinstance(fixed, AIError):
                await self._verify(repos, ctx, caller, [i for i in fixed if i.report.passed])
        for item in items:
            if item.draft is None:
                await self._failed(repos, ctx, item, report)
            else:
                await self._finish(repos, ctx, item, item.draft, languages, report)
            await repos.commit()

    async def _draft(
        self,
        repos: Repositories,
        ctx: RunContext,
        caller: AICaller,
        operation: str,
        items: list[Item],
    ) -> list[Item] | AIError:
        """``draft`` or ``rewrite``; the answered items get their draft and a fresh report."""
        payload = [i.data() for i in items]
        if operation == "rewrite":
            for data, item in zip(payload, items, strict=True):
                assert item.draft is not None
                data["draft"] = item.draft.model_dump()
                data["problems"] = item.report.lines()
        work = caller.provider.rewrite if operation == "rewrite" else caller.provider.draft
        result = await caller.call(
            repos,
            ctx,
            operation,
            [i.article.id for i in items],
            lambda: work(payload, event_types=self._event_types),
        )
        if isinstance(result, AIError):
            return result
        by_id = {answer.id: answer for answer in reversed(result.data.items)}
        answered = []
        for item in items:
            found = by_id.get(item.key)
            if found is None:
                continue
            draft = item.take(BaseDraft.model_validate(found.model_dump(exclude={"id"})).cleaned())
            item.model = result.usage.model
            item.prompt_version = result.usage.prompt_version
            item.rewritten = operation == "rewrite"
            item.report = self.check(draft, item.source, self._certainty(item))
            answered.append(item)
        return answered

    def _certainty(self, item: Item) -> Certainty:
        source = self._cfg.source(item.article.source_id)
        return certainty_of(
            official_source=source is not None and source.official, rumor=item.rumor
        )

    def check(self, draft: BaseDraft, source: guard.Source, certainty: Certainty) -> GuardReport:
        return guard.check(
            draft,
            source,
            english=self._rules["en"],
            cfg=self._cfg.pipeline.guard,
            certainty=certainty,
            platforms=self.platforms,
        )

    async def _verify(
        self, repos: Repositories, ctx: RunContext, caller: AICaller, items: list[Item]
    ) -> None:
        """Guard layer 2. An unavailable check is an issue, never a pass."""
        if not self._ai.verify or not items:
            return
        if caller.stopped or caller.left < 1:
            for item in items:
                item.report.add("verification_unavailable", "no AI budget left")
            return
        payload = []
        for item in items:
            assert item.draft is not None
            claims = [{"index": n, "text": c.text} for n, c in enumerate(item.draft.claims)]
            payload.append(
                {
                    "id": item.key,
                    "source_text": item.source.text,
                    "draft": {"title": item.draft.title, "summary": item.draft.summary},
                    "claims": claims,
                }
            )
        result = await caller.call(
            repos,
            ctx,
            "verify",
            [i.article.id for i in items],
            lambda: caller.provider.verify(payload),
        )
        verdicts = {} if isinstance(result, AIError) else {v.id: v for v in result.data.items}
        for item in items:
            verdict = verdicts.get(item.key)
            if verdict is None:
                why = str(result)[:120] if isinstance(result, AIError) else "no verdict"
                item.report.add("verification_unavailable", why)
                continue
            claims_text = [c.text for c in item.draft.claims] if item.draft else []
            for judged in verdict.claims:
                if not judged.supported and judged.index < len(claims_text):
                    item.report.add("unsupported_claim", claims_text[judged.index])
            for statement in verdict.unsupported_statements:
                if statement.strip():
                    item.report.add("unsupported_statement", statement)

    # ---------------------------------------------------------------- results
    async def _failed(
        self, repos: Repositories, ctx: RunContext, item: Item, report: BaseReport
    ) -> None:
        now = ctx.now()
        report.failed += 1
        await ctx.event(
            repos, "warning", "ai_item_failed", article=item.article.id, error=item.failure
        )
        if item.job.attempts >= self._ai.max_attempts:
            item.article.review_reason = f"ai_failed: {item.failure}"[:300]
            item.article.certainty = self._certainty(item).value
            await self._route(repos, item.article, ArticleStatus.PENDING_REVIEW, ctx, report)
            await repos.jobs.finish(item.job, JobStatus.FAILED, now, error=item.failure)
        else:  # a later run, not this run's claim loop
            await repos.jobs.finish(
                item.job, JobStatus.PENDING, now, error=item.failure, retry_at=now + RETRY_AFTER
            )

    async def _route(
        self,
        repos: Repositories,
        article: Article,
        status: ArticleStatus,
        ctx: RunContext,
        report: BaseReport,
    ) -> None:
        await repos.articles.set_status(article, status, ctx.now(), article.review_reason or "auto")
        report.routed[status.value] = report.routed.get(status.value, 0) + 1

    def kept_names(self, article: Article, draft: BaseDraft) -> list[str]:
        """The official names of the text that no translation may change."""
        declared = [n.name for n in draft.names if n.kind in KEPT_KINDS]
        known = known_names(self._cfg.gaming, article.franchises, article.publishers)
        names = [n for n in declared if has_name(n, draft.text)]
        names += [n for n in known if has_name(n, draft.text, case=True)]
        names += [n for n in self.platforms.find(draft.text) if has_name(n, draft.text, case=True)]
        return list(dict.fromkeys(names))

    async def _finish(
        self,
        repos: Repositories,
        ctx: RunContext,
        item: Item,
        draft: BaseDraft,
        languages: Sequence[str],
        report: BaseReport,
    ) -> None:
        article, cfg, now = item.article, self._cfg, ctx.now()
        certainty = self._certainty(item)
        release = guard.release_date(draft, item.source, cfg.pipeline.guard)
        platforms, _ = self.platforms.accepted(draft.platforms, item.source.text)
        base = await repos.texts.add_base(
            BaseTextRow(
                article_id=article.id,
                origin="rewrite" if item.rewritten else "ai",
                prompt_version=item.prompt_version,
                model=item.model,
                title=draft.title,
                summary=draft.summary,
                platforms=platforms,
                release=None
                if release is None
                else {
                    "year": release.year,
                    "month": release.month,
                    "day": release.day,
                    "quarter": release.quarter,
                },
                game=draft.game,
                names=self.kept_names(article, draft),
                draft=draft.model_dump(),
                guard=item.report.as_dict(),
                created_at=now,
            )
        )
        article.base_text_id = base.id
        article.certainty = certainty.value

        by_rules = EventType(article.event_type)
        event = by_rules
        if by_rules not in ALWAYS_SENSITIVE and draft.event is not EventType.OTHER:
            event = draft.event
            article.event_type = event.value
        source = cfg.source(article.source_id)
        passed = item.report.passed
        importance = scoring.importance(
            source_priority=source.priority if source else 50,
            event_weight=cfg.editorial.weight(event),
            factors=draft.importance,
            age_hours=max(0.0, (now - article.effective_at) / timedelta(hours=1)),
            cfg=cfg.pipeline.scoring,
        )
        ruled = verdict(cfg, article, event, draft.title)
        score = max(0, min(100, importance.value + ruled.importance))
        left_out = f"rule:{ruled.rule}" if ruled.action == "skip" else None
        if left_out is None and await over_limit(repos, cfg, event, score, now):
            left_out = f"daily_limit:{event.value}"
        if left_out is not None:  # before the stories: nothing may be merged into it
            article.importance_score = score
            article.review_reason = left_out
            await self._route(repos, article, ArticleStatus.FILTERED, ctx, report)
            await repos.jobs.finish(item.job, JobStatus.DONE, now, details={"route": left_out})
            report.prepared += 1
            return
        sensitive = sensitive_reasons(
            cfg.editorial,
            events=[by_rules, *item.events],
            rules_reason=item.rules_reason,
            rumor=item.rumor,
            accusation=draft.accusation,
        )
        placement = await self.stories.place(
            repos,
            ctx,
            article,
            base,
            draft,
            figures=guard.figures(draft, item.source, self._rules["en"], cfg.pipeline.guard),
            sensitive=sensitive,
            guard_passed=passed,
        )
        state = ("after_rewrite" if item.rewritten else "passed") if passed else "failed"
        confidence = lead_confidence(cfg, article, placement.story if placement else None, state)
        article.importance_score, article.confidence_score = score, confidence.value
        article.scores = {
            "importance": importance.as_dict() | {"value": score, "rules": ruled.importance},
            "confidence": confidence.as_dict(),
        }
        if article.status == ArticleStatus.MERGED.value:
            report.routed["merged"] = report.routed.get("merged", 0) + 1
            await repos.jobs.finish(
                item.job, JobStatus.DONE, now, details={"route": "merged", "base": base.id}
            )
            report.prepared += 1
            return
        decision = route(
            editorial=cfg.editorial,
            event=event,
            guard_passed=passed,
            insufficient=draft.insufficient_information,
            sensitive=sensitive,
            story_notes=placement.notes if placement else (),
            confidence=confidence.value,
            importance=score,
            rule=ruled,
        )
        article.review_reason = None if decision.status is ArticleStatus.QUEUED else decision.reason
        await self._route(repos, article, decision.status, ctx, report)
        if decision.status is ArticleStatus.QUEUED:
            urgent = await mark_breaking(repos, cfg, article, now)
            priority = BREAKING_PRIORITY if urgent else score
            await repos.deliveries.open(article, languages, now, priority)
            await record(repos, cfg, article, base)
        await repos.jobs.finish(
            item.job, JobStatus.DONE, now, details={"route": decision.reason, "base": base.id}
        )
        report.prepared += 1
