"""AI stage: Persian title and summary → guards → scores → route.

Per batch of ``ai.articles_per_call`` items (one source report each):
1. cache: a valid summary of exactly the same text with the same prompt is reused (no call);
2. ``summarize`` (one call) with the glossary terms found in each text;
3. the deterministic guards (domain/guard.py, domain/finance_guard.py) → for the drafts that
   passed, one ``verify`` call → ONE ``rewrite`` (+ verify) for any issue → still failing → a human;
4. the report's story (services/stories.py): the lead of a new one, a support (merged: no post,
   more confidence), an update (a reply under the story's post) or a contradiction (a human sees
   both values). A plain repeat of a prepared story is merged before step 1, without a call;
5. importance + confidence (domain/scoring.py), then the route (domain/editorial.py): ``queued``
   (+ a publish job) or ``pending_review``; then the owner's rules and the 🚨 flag, which can
   never publish more. What the screening held stays
   held for a human, whatever the AI says about it;
6. new names → unverified glossary proposals.

Every call is an ``ai_runs`` row (tokens, cost, prompt version). Budget: per run, and the daily
quota spread over the day (domain/quota.py). Quota exhausted or provider down → the jobs go back
unchanged and the stage stops; a failing item goes to a human after ``ai.max_attempts``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from wanger_trade.ai.provider import (
    AIBudgetExhausted,
    AIError,
    AIProvider,
    AIResult,
    AIUnavailable,
)
from wanger_trade.config.models import AIConfig, AppConfig
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import AIRun, Article, ProcessingJob, Summary
from wanger_trade.domain import breaking, rules, scoring
from wanger_trade.domain import guard as guard_layer1
from wanger_trade.domain.editorial import Route, final_event, route, sensitive_reasons
from wanger_trade.domain.enums import (
    ArticleStatus,
    EventType,
    JobStatus,
    Stage,
    StoryRole,
    SummaryOrigin,
)
from wanger_trade.domain.finance_guard import FIGURE_EVENTS, FinanceGuard
from wanger_trade.domain.freshness import too_old
from wanger_trade.domain.glossary import Glossary, Name, for_prompt
from wanger_trade.domain.guard import GuardReport
from wanger_trade.domain.quota import paced_allowance
from wanger_trade.domain.summary import SummaryDraft
from wanger_trade.domain.text import normalize_for_match, truncate
from wanger_trade.services.context import RunContext
from wanger_trade.services.stories import NAME_TYPES, StoryService

log = logging.getLogger("wanger_trade.ai")

#: entity types that become glossary proposals
NAME_KINDS = frozenset({"person", "organization", "company", "indicator", "term"})
RETRY_AFTER_MINUTES = 10
DAILY_QUOTA_KEY = "ai.daily_quota"  # a daily limit Google stated in a 429 (overrides config)


@dataclass(slots=True)
class AIReport:
    processed: int = 0
    cached: int = 0
    calls: int = 0
    failed: int = 0
    expired: int = 0
    merged_before_ai: int = 0
    routed: dict[str, int] = field(default_factory=dict)
    skipped: str | None = None
    stopped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "processed": self.processed,
            "cached": self.cached,
            "calls": self.calls,
            "failed": self.failed,
            "expired": self.expired,
            "merged_before_ai": self.merged_before_ai,
            "routed": dict(self.routed),
            "skipped": self.skipped,
            "stopped": self.stopped,
        }


class Budget:
    def __init__(self, calls: int) -> None:
        self.left = max(0, calls)

    def fits(self, calls: int) -> bool:
        return self.left >= calls

    def take(self) -> None:
        if self.left <= 0:
            raise AIBudgetExhausted("AI budget for this run is used up")
        self.left -= 1


@dataclass(slots=True)
class Item:
    job: ProcessingJob
    article: Article
    key: str  # the id the model sees
    text: str  # exactly what the model saw (title + text); the guard checks against it
    source_hash: str
    names: list[Name]
    draft: SummaryDraft | None = None
    report: GuardReport = field(default_factory=GuardReport)
    origin: SummaryOrigin = SummaryOrigin.AI
    rewritten: bool = False
    model: str | None = None
    failure: str | None = None

    def data(self) -> dict[str, Any]:
        """What the model sees for this item (all of it is untrusted data)."""
        return {
            "id": self.key,
            "language": self.article.language,
            "market": self.article.market,
            "text": self.text,
            "glossary": for_prompt(self.names),
        }


def quota_day_start(now: datetime, timezone: str) -> datetime:
    local = now.astimezone(ZoneInfo(timezone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)


async def daily_quota(repos: Repositories, ai: AIConfig) -> int:
    value = await repos.settings.get(DAILY_QUOTA_KEY)
    try:
        return min(int(value), ai.max_calls_per_day) if value else ai.max_calls_per_day
    except (TypeError, ValueError):
        return ai.max_calls_per_day


def source_text(article: Article, limit: int) -> str:
    body = article.content_original or article.description_original or ""
    if article.description_original and article.description_original not in body:
        body = f"{article.description_original}\n\n{body}"
    return truncate(f"{article.title_original}\n\n{body}".strip(), limit)


def _known(names: Sequence[Name]) -> list[str]:
    return [s for n in names if n.kind in NAME_TYPES for s in (n.original, n.fa, *n.aliases)]


def _by_id[T](answers: Sequence[T], items: Sequence[Item]) -> dict[str, T]:
    """Answers keyed by id; only ids we asked for count (the model cannot add items)."""
    wanted = {i.key for i in items}
    out: dict[str, T] = {}
    for answer in answers:
        answer_id = getattr(answer, "id", None)
        if answer_id in wanted and answer_id not in out:
            out[str(answer_id)] = answer
    return out


class AIStage:
    def __init__(
        self,
        config: AppConfig,
        provider: AIProvider | None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._cfg = config
        self._ai = config.pipeline.ai
        self._provider = provider
        self._sleep = sleep
        self._calls_made = 0
        self._stop: str | None = None
        self._event_types = [e.value for e in EventType]
        self._finance = FinanceGuard(config)
        self._stories = StoryService(config, self._finance)
        self._glossary = Glossary([])
        self._rules = config.rules.compiled()

    @property
    def provider(self) -> AIProvider | None:
        return self._provider if self.active else None

    @property
    def active(self) -> bool:
        """Persian summaries are made in this run (AI on and a key configured)."""
        return self._ai.enabled and self._provider is not None

    # ---------------------------------------------------------------- the stage
    async def run(self, repos: Repositories, ctx: RunContext) -> AIReport:
        report = AIReport()
        if not self.active:
            report.skipped = "disabled" if not self._ai.enabled else "no_api_key"
            return report
        self._calls_made = 0
        self._stop = None
        budget = await self._budget(repos, ctx)
        self._stories.start()
        glossary: Glossary | None = None  # read only when there is work
        lease = timedelta(minutes=max(10, self._cfg.pipeline.locks.run_ttl_minutes))
        while self._stop is None:
            jobs = await repos.jobs.claim(
                Stage.AI, ctx.run_id, ctx.now(), lease, self._ai.articles_per_call
            )
            await repos.commit()
            if not jobs:
                break
            if glossary is None:
                glossary = self._glossary = Glossary(await self._names(repos))
            items = await self._items(repos, ctx, jobs, glossary, report)
            items = [
                i for i in items if not await self._from_cache(repos, ctx, i, glossary, report)
            ]
            if not items:
                continue
            need = 1 + (1 if self._ai.verify else 0)
            if not budget.fits(need):
                await self._release(repos, ctx, items)
                self._stop = "budget"
                break
            await self._batch(repos, ctx, budget, items, glossary, report)
        report.calls = self._calls_made
        report.stopped = self._stop
        return report

    async def _names(self, repos: Repositories) -> list[Name]:
        return [
            Name(
                original=row.original_name,
                fa=row.name_fa,
                kind=row.kind,
                verified=row.verified_by_human,
                aliases=tuple(row.aliases or ()),
            )
            for row in await repos.glossary.all()
        ]

    async def allowance(self, repos: Repositories, ctx: RunContext) -> int:
        if not self.active:
            return 0
        return (await self._budget(repos, ctx)).left

    async def _budget(self, repos: Repositories, ctx: RunContext) -> Budget:
        now = ctx.now()
        reset = quota_day_start(now, self._ai.quota_reset_timezone)
        used = await repos.ai_runs.count_since(reset)
        quota = await daily_quota(repos, self._ai)
        if ctx.dry_run:
            per_run = self._ai.dry_run_max_calls
        elif self._ai.pace_daily_quota:
            per_run = paced_allowance(
                quota=quota,
                used=used,
                elapsed_fraction=(now - reset) / timedelta(days=1),
                interval_fraction=self._ai.run_interval_minutes / (24 * 60),
                per_run_cap=self._ai.max_calls_per_run,
            )
        else:
            per_run = self._ai.max_calls_per_run
        return Budget(max(0, min(per_run, quota - used)))

    async def _items(
        self,
        repos: Repositories,
        ctx: RunContext,
        jobs: list[ProcessingJob],
        glossary: Glossary,
        report: AIReport,
    ) -> list[Item]:
        items: list[Item] = []
        max_age = self._cfg.pipeline.publish.max_article_age_hours
        version = self._provider.prompt_version("summarize") if self._provider else ""
        for job in jobs:
            article = await repos.articles.get(job.article_id)
            now = ctx.now()
            if article is None or article.status != ArticleStatus.AI_PENDING.value:
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error="not ai_pending")
                continue
            if too_old(article.effective_at, now, max_age):  # never old news
                await repos.articles.set_status(
                    article, ArticleStatus.EXPIRED, now, "too old before the AI got to it"
                )
                await repos.jobs.finish(job, JobStatus.SKIPPED, now, error="expired")
                report.expired += 1
                continue
            text = source_text(article, self._ai.max_input_chars_per_article)
            names = glossary.find(text)
            story = await self._stories.attach_before_ai(repos, ctx, article, text, _known(names))
            if story is not None:  # a plain repeat of a prepared story: no AI call
                await repos.jobs.finish(
                    job, JobStatus.DONE, now, details={"story": story.id, "before_ai": True}
                )
                report.merged_before_ai += 1
                report.routed["merged"] = report.routed.get("merged", 0) + 1
                continue
            digest = hashlib.sha256(f"{version}\n{text}".encode()).hexdigest()
            items.append(
                Item(
                    job=job,
                    article=article,
                    key=str(article.id),
                    text=text,
                    source_hash=digest,
                    names=names,
                )
            )
        await repos.commit()
        return items

    async def _release(self, repos: Repositories, ctx: RunContext, items: Sequence[Item]) -> None:
        """Back to the queue untouched (budget/quota/provider down): no attempt is counted."""
        now = ctx.now()
        for item in items:
            item.job.attempts = max(0, item.job.attempts - 1)
            await repos.jobs.finish(item.job, JobStatus.PENDING, now, retry_at=now)
        await repos.commit()

    # ---------------------------------------------------------------- calls
    async def _call[T: BaseModel](
        self,
        repos: Repositories,
        ctx: RunContext,
        budget: Budget,
        operation: str,
        items: Sequence[Item],
        work: Callable[[], Awaitable[AIResult[T]]],
    ) -> AIResult[T]:
        ids = [i.article.id for i in items]
        return await self.call(repos, ctx, budget, operation, ids, work)

    async def call[T: BaseModel](
        self,
        repos: Repositories,
        ctx: RunContext,
        budget: Budget,
        operation: str,
        article_ids: list[int],
        work: Callable[[], Awaitable[AIResult[T]]],
    ) -> AIResult[T]:
        """One provider call: budget, spacing and its ``ai_runs`` row. Also used for the
        translations (services/editions.py), so all calls share one quota and one rhythm."""
        assert self._provider is not None
        budget.take()
        if self._calls_made:
            await self._sleep(60.0 / self._ai.requests_per_minute)
        self._calls_made += 1
        record = AIRun(
            run_id=ctx.run_id,
            provider=self._provider.name,
            model=self._provider.model_for(operation),
            operation=operation,
            prompt_version=self._provider.prompt_version(operation),
            article_ids=article_ids,
            started_at=ctx.now(),
        )
        try:
            result = await work()
        except AIError as exc:
            record.status = exc.status
            record.error = str(exc)[:2000]
            record.response_excerpt = exc.raw[:4000] or None
            self._usage(record, exc.usage)
            record.finished_at = ctx.now()
            await repos.ai_runs.add(record)
            if isinstance(exc, AIBudgetExhausted) and exc.daily_limit:
                await repos.settings.set(DAILY_QUOTA_KEY, exc.daily_limit, ctx.now())
            await repos.commit()
            raise
        record.status = "ok"
        record.response_excerpt = result.raw[:4000]
        self._usage(record, result.usage)
        record.finished_at = ctx.now()
        await repos.ai_runs.add(record)
        await repos.commit()
        return result

    @staticmethod
    def _usage(record: AIRun, usage: Any) -> None:
        if usage is None:
            record.input_tokens = record.output_tokens = record.thinking_tokens = 0
            record.cost_usd = 0.0
            return
        record.model = usage.model
        record.prompt_version = usage.prompt_version
        record.input_tokens = usage.input_tokens
        record.output_tokens = usage.output_tokens
        record.thinking_tokens = usage.thinking_tokens
        record.cost_usd = usage.cost_usd

    def _stopping(self, exc: AIError, budget: Budget) -> bool:
        """Provider quota or outage (not our own per-run budget): stop the stage."""
        ours = isinstance(exc, AIBudgetExhausted) and budget.left == 0 and not exc.daily_limit
        if isinstance(exc, (AIBudgetExhausted, AIUnavailable)) and not ours:
            self._stop = f"{exc.status}: {str(exc)[:150]}"
            return True
        return False

    # ---------------------------------------------------------------- batch
    async def _batch(
        self,
        repos: Repositories,
        ctx: RunContext,
        budget: Budget,
        items: list[Item],
        glossary: Glossary,
        report: AIReport,
    ) -> None:
        assert self._provider is not None
        provider = self._provider
        payload = [i.data() for i in items]
        try:
            result = await self._call(
                repos,
                ctx,
                budget,
                "summarize",
                items,
                lambda: provider.summarize(payload, event_types=self._event_types),
            )
        except AIError as exc:
            if self._stopping(exc, budget):
                await self._release(repos, ctx, items)
                return
            for item in items:
                item.failure = f"{exc.status}: {str(exc)[:200]}"
                await self._failed(repos, ctx, item, report)
            await repos.commit()
            return
        answers = _by_id(result.data.articles, items)
        for item in items:
            answer = answers.get(item.key)
            if answer is None:
                item.failure = "no answer for this item"
                continue
            item.draft = SummaryDraft.model_validate(answer.model_dump(exclude={"id"})).cleaned()
            item.model = result.usage.model
            item.report = self._guard(item, glossary)
        ready = [i for i in items if i.draft is not None]
        await self._verify(repos, ctx, budget, [i for i in ready if i.report.passed])
        failing = [i for i in ready if not i.report.passed]
        if failing and self._ai.rewrite_on_failure and self._stop is None:
            await self._rewrite(repos, ctx, budget, failing, glossary)
        for item in items:
            if item.draft is None:
                await self._failed(repos, ctx, item, report)
            else:
                await self._finish(repos, ctx, item, glossary, report)
            await repos.commit()

    def _guard(self, item: Item, glossary: Glossary) -> GuardReport:
        assert item.draft is not None
        report = guard_layer1.check(
            item.draft,
            item.text,
            self._cfg.pipeline.guard,
            glossary.verified_map(item.names),
            self._finance.source_assets(item.text),
        )
        report.extend(self._finance.check(item.draft, item.text, item.article.language))
        return report

    async def _verify(
        self, repos: Repositories, ctx: RunContext, budget: Budget, items: list[Item]
    ) -> None:
        """Guard layer 2. Unavailable verification is an issue, never a pass."""
        if not self._ai.verify or not items:
            return
        assert self._provider is not None
        provider = self._provider
        payload = []
        for i in items:
            assert i.draft is not None
            payload.append(
                {
                    "id": i.key,
                    "source_text": i.text,
                    "draft": {
                        "title": i.draft.title,
                        "summary": i.draft.summary,
                        "figures": i.draft.figures.model_dump() if i.draft.figures else None,
                    },
                    "claims": [{"index": n, "text": c.text} for n, c in enumerate(i.draft.claims)],
                }
            )
        try:
            result = await self._call(
                repos, ctx, budget, "verify", items, lambda: provider.verify(payload)
            )
        except AIError as exc:
            for item in items:
                item.report.add("verification_unavailable", str(exc)[:120])
            self._stopping(exc, budget)
            return
        verdicts = _by_id(result.data.articles, items)
        for item in items:
            verdict = verdicts.get(item.key)
            if verdict is None:
                item.report.add("verification_unavailable", "no verdict for this item")
                continue
            claims = item.draft.claims if item.draft else []
            for judged in verdict.claims:
                if not judged.supported and judged.index < len(claims):
                    item.report.add("unsupported_claim", claims[judged.index].text)
            for statement in verdict.unsupported_statements:
                if statement.strip():
                    item.report.add("unsupported_statement", statement)

    async def _rewrite(
        self,
        repos: Repositories,
        ctx: RunContext,
        budget: Budget,
        items: list[Item],
        glossary: Glossary,
    ) -> None:
        if not budget.fits(1 + (1 if self._ai.verify else 0)):
            return  # no room to rewrite AND re-verify: a human takes it
        assert self._provider is not None
        provider = self._provider
        payload = [
            {
                **i.data(),
                "draft": i.draft.model_dump() if i.draft else {},
                "problems": guard_layer1.unsupported_parts(i.report),
            }
            for i in items
        ]
        try:
            result = await self._call(
                repos,
                ctx,
                budget,
                "rewrite",
                items,
                lambda: provider.rewrite(payload, event_types=self._event_types),
            )
        except AIError as exc:  # the failed drafts keep their reports: a human takes them
            self._stopping(exc, budget)
            return
        answers = _by_id(result.data.articles, items)
        rewritten: list[Item] = []
        for item in items:
            answer = answers.get(item.key)
            if answer is None:
                continue
            item.draft = SummaryDraft.model_validate(answer.model_dump(exclude={"id"})).cleaned()
            item.report = self._guard(item, glossary)
            item.origin = SummaryOrigin.REWRITE
            item.rewritten = True
            item.model = result.usage.model
            rewritten.append(item)
        await self._verify(repos, ctx, budget, [i for i in rewritten if i.report.passed])

    async def _from_cache(
        self,
        repos: Repositories,
        ctx: RunContext,
        item: Item,
        glossary: Glossary,
        report: AIReport,
    ) -> bool:
        assert self._provider is not None
        hit = await repos.summaries.cached(
            item.source_hash, self._provider.prompt_version("summarize")
        )
        if hit is None:
            return False
        item.draft = SummaryDraft.model_validate(
            {**(hit.draft or {}), "title": hit.title, "summary": hit.summary}
        )
        item.report = self._guard(item, glossary)  # again: the rules may have changed
        if not item.report.passed:
            item.draft, item.report = None, GuardReport()
            return False
        item.origin = SummaryOrigin(hit.origin)
        item.rewritten = hit.origin == SummaryOrigin.REWRITE.value
        item.model = hit.model
        await self._finish(repos, ctx, item, None, report, reuse=hit)
        await repos.commit()
        report.cached += 1
        return True

    # ---------------------------------------------------------------- results
    async def _failed(
        self, repos: Repositories, ctx: RunContext, item: Item, report: AIReport
    ) -> None:
        now = ctx.now()
        article = item.article
        article.ai_attempts = item.job.attempts
        report.failed += 1
        await ctx.event(repos, "warning", "ai_item_failed", article=article.id, error=item.failure)
        if item.job.attempts >= self._ai.max_attempts:
            article.review_reason = f"ai_failed: {item.failure}"[:300]
            await repos.articles.set_status(
                article, ArticleStatus.PENDING_REVIEW, now, article.review_reason
            )
            await repos.jobs.finish(item.job, JobStatus.FAILED, now, error=item.failure)
            report.routed["pending_review"] = report.routed.get("pending_review", 0) + 1
        else:  # a later run, not this run's claim loop
            retry = now + timedelta(minutes=RETRY_AFTER_MINUTES)
            await repos.jobs.finish(
                item.job, JobStatus.PENDING, now, error=item.failure, retry_at=retry
            )

    async def _finish(
        self,
        repos: Repositories,
        ctx: RunContext,
        item: Item,
        glossary: Glossary | None,
        report: AIReport,
        *,
        reuse: Summary | None = None,
    ) -> None:
        assert item.draft is not None
        now = ctx.now()
        article = item.article
        draft = item.draft
        cfg = self._cfg

        source = cfg.source(article.source_id)
        official = source is not None and source.is_official
        market = cfg.markets.get(article.market)
        event = final_event(article.event_type, draft.event_type, official=official)
        if draft.figures is not None and event.value not in FIGURE_EVENTS:
            draft = draft.model_copy(update={"figures": None})
            item.draft = draft
        age_hours = max(0.0, (now - article.effective_at) / timedelta(hours=1))
        importance = scoring.importance(
            source_priority=source.priority if source else 50,
            market_weight=market.weight if market else 50,
            factors=draft.importance,
            age_hours=age_hours,
            cfg=cfg.pipeline.scoring,
        )
        guard_state = (
            ("after_rewrite" if item.rewritten else "passed") if item.report.passed else "failed"
        )
        placement = await self._stories.place(
            repos,
            ctx,
            article,
            draft,
            item.text,
            event=event,
            names=self._story_names(item, draft),
            guard_passed=item.report.passed,
        )
        conf = self._stories.confidence(article, guard_state, placement)
        screening = article.classification or {}
        sensitive = sensitive_reasons(
            cfg.editorial,
            held_for=[
                *(
                    screening.get("verdict_reasons") or []
                    if screening.get("verdict") == "hold"
                    else []
                ),
                *(placement.sensitive if placement else []),
            ],
            event=event,
            ai_event=draft.event_type,
            official=official,
        )
        decision = route(
            editorial=cfg.editorial,
            event=event,
            guard_passed=item.report.passed,
            insufficient=draft.insufficient_information,
            sensitive=sensitive,
            confidence=conf.value,
            importance=importance.value,
            contradicted=placement is not None and placement.contradicted,
        )
        ruled = rules.apply(
            self._rules,
            {
                "event_type": event.value,
                "market": article.market,
                "assets": list(article.assets or []),
                "source": article.source_id,
                "source_type": source.source_type.value if source else None,
                "language": article.language,
                "confidence": conf.value,
                "importance": importance.value,
                "independent_sources": placement.story.independent_sources if placement else 1,
                "official": official,
                "official_confirmation": bool(placement and placement.story.official_confirmation),
                "story_role": placement.role.value if placement else None,
            },
        )
        # a rule can only stop what every safety check let through
        if decision.status is ArticleStatus.QUEUED and ruled.human_review:
            decision = Route(ArticleStatus.PENDING_REVIEW, f"rule:{ruled.human_review}")
        urgent = breaking.candidate(
            event, importance.value, cfg.pipeline.breaking, rule=ruled.breaking
        )
        if placement is not None and placement.role is StoryRole.SUPPORT:
            decision = Route(ArticleStatus.MERGED, f"same story #{placement.story.id}")

        if reuse is None:
            summary = await repos.summaries.add(
                Summary(
                    article_id=article.id,
                    language=self._ai.output_language,
                    origin=item.origin.value,
                    prompt_version=self._provider.prompt_version("summarize")
                    if self._provider
                    else "",
                    model=item.model,
                    source_hash=item.source_hash,
                    title=draft.title,
                    summary=draft.summary,
                    event_type=event.value,
                    draft=draft.model_dump(),
                    insufficient=draft.insufficient_information,
                    guard=item.report.as_dict(),
                    valid=item.report.passed,
                    created_at=now,
                )
            )
            summary_id = summary.id
        else:
            summary_id = reuse.id

        article.summary_id = summary_id
        article.event_type = event.value
        article.importance_score = importance.value
        article.confidence_score = conf.value
        article.scores = {
            "importance": importance.as_dict(),
            "confidence": conf.as_dict(),
            "route": decision.reason,
            **(
                {"story": placement.story.id, "story_role": placement.role.value}
                if placement
                else {}
            ),
            "priority": importance.value + ruled.priority + (breaking.PRIORITY if urgent else 0),
            **({"rules": ruled.matched} if ruled.matched else {}),
            **({breaking.CANDIDATE: urgent} if urgent else {}),
        }
        article.ai_attempts = item.job.attempts
        waits = decision.status is ArticleStatus.PENDING_REVIEW
        article.review_reason = decision.reason[:300] if waits else None
        await repos.articles.set_status(article, decision.status, now, decision.reason)
        if decision.status is ArticleStatus.QUEUED:
            await repos.jobs.enqueue(
                article.id, Stage.PUBLISH, now, article.scores["priority"], reset=True
            )
        await repos.jobs.finish(
            item.job,
            JobStatus.DONE,
            now,
            details={
                "route": decision.reason,
                "guard": guard_state,
                "cached": reuse is not None,
            },
        )
        if placement is not None:
            await self._stories.after_route(
                repos,
                ctx,
                placement,
                article,
                draft,
                sensitive=sensitive,
                guard_passed=item.report.passed,
            )
        if glossary is not None:
            await self._propose_names(repos, ctx, item, glossary)
        report.processed += 1
        report.routed[decision.status.value] = report.routed.get(decision.status.value, 0) + 1

    def _story_names(self, item: Item, draft: SummaryDraft) -> list[str]:
        """People and companies of the report in every spelling known (the Persian one meets a
        Persian report); only names that really are in the source text."""
        source = normalize_for_match(item.text)
        out = _known(item.names)
        for entity in draft.entities:
            if entity.type in NAME_TYPES and normalize_for_match(entity.original) in source:
                name = self._glossary.get(entity.original)
                out += [entity.original, entity.fa, *(name.aliases if name else ())]
        return list(dict.fromkeys(out))

    async def _propose_names(
        self, repos: Repositories, ctx: RunContext, item: Item, glossary: Glossary
    ) -> None:
        """Names the glossary does not know become unverified proposals (only names
        that really are in the source text, with the original spelling kept)."""
        assert item.draft is not None
        source = normalize_for_match(item.text)
        for entity in item.draft.entities:
            key = normalize_for_match(entity.original)
            if entity.type not in NAME_KINDS or len(key) < 2 or not entity.fa.strip():
                continue
            if glossary.get(entity.original) is not None or key not in source:
                continue
            await repos.glossary.propose(
                key=key,
                original=entity.original,
                fa=entity.fa,
                kind=entity.type,
                article_id=item.article.id,
                now=ctx.now(),
            )
