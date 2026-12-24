"""Extra channels and languages (config/channels.yaml), after the main channel.

Only items the main target already sent are passed on, so every guard, every decision and every
edit of the owner is in the Persian text before it reaches another channel:
- a Persian channel gets the same post;
- another language gets a translation of that checked text: rules first (domain/translation.py),
  then one AI check. A refused translation closes only its own language, for good;
- a story whose reports disagree stays Persian: both values go out as the owner saw them.

Same protocol as the main channel (claim → send → record), key ``edition:<channel>:<article>``
within the chat. In test mode every enabled channel posts to the test channel, with its name above
the post. Calls share the AI quota; news come first, translations take what is left.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from wanger_trade.ai.provider import AIBudgetExhausted, AIError, AIUnavailable
from wanger_trade.config.models import AppConfig, ChannelConfig, LanguagePack
from wanger_trade.db.repositories import Repositories
from wanger_trade.db.tables import Article, Channel, Summary
from wanger_trade.domain import breaking
from wanger_trade.domain.chatref import ChatRef
from wanger_trade.domain.enums import PostStatus, PublishMode, StoryRole, SummaryOrigin
from wanger_trade.domain.finance_guard import FIGURE_EVENTS, FinanceGuard
from wanger_trade.domain.translation import TranslationRules, figures_in
from wanger_trade.formatting.edition import render_edition
from wanger_trade.formatting.telegram_html import esc
from wanger_trade.services.ai_stage import AIStage, Budget
from wanger_trade.services.context import RunContext
from wanger_trade.services.posts import PostBuilder
from wanger_trade.services.publish import PublishService, PublishSetupError, Target

PERSIAN = "fa"


@dataclass(slots=True)
class EditionReport:
    sent: dict[str, int] = field(default_factory=dict)
    refused: int = 0
    calls: int = 0
    waiting: int = 0  # translations left for the next run
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": dict(self.sent),
            "refused": self.refused,
            "calls": self.calls,
            "waiting": self.waiting,
            "problems": self.problems,
        }


@dataclass(frozen=True, slots=True)
class Edition:
    cfg: ChannelConfig
    target: Target
    channel: Channel

    def key(self, article_id: int) -> str:
        return f"edition:{self.cfg.id}:{self.channel.id}:{article_id}"


@dataclass(frozen=True, slots=True)
class Work:
    """One article that needs one language."""

    article: Article
    base: Summary
    language: str
    pack: LanguagePack

    @property
    def id(self) -> str:
        return f"{self.article.id}:{self.language}"

    @property
    def source_hash(self) -> str:
        text = f"{self.base.title}\n{self.base.summary}"
        return hashlib.sha256(text.encode()).hexdigest()


class EditionService:
    def __init__(
        self,
        config: AppConfig,
        publisher: PublishService,
        ai: AIStage,
        chats: Mapping[str, ChatRef] | None = None,
    ) -> None:
        self._cfg = config
        self._settings = config.pipeline.editions
        self._publisher = publisher
        self._ai = ai
        self._chats = dict(chats or {})
        self._posts = PostBuilder(config)
        self._finance = FinanceGuard(config)
        languages = config.languages
        self._rules = {
            code: TranslationRules(code, pack, languages.doubt_fa)
            for code, pack in languages.languages.items()
        }

    @property
    def enabled(self) -> list[ChannelConfig]:
        if not self._settings.enabled:
            return []
        return [c for c in self._cfg.channels.channels if c.enabled]

    # ---------------------------------------------------------------- the stage
    async def run(self, repos: Repositories, ctx: RunContext, main: Target) -> EditionReport:
        report = EditionReport()
        if not self.enabled:
            return report
        editions = await self._open(repos, ctx, main, report)
        articles = await self._articles(repos, ctx, main)
        todo = await self._todo(repos, ctx, editions, articles)
        texts = await self._translations(repos, ctx, todo, report)
        room = self._settings.max_posts_per_run
        for edition, wanted in todo:
            for article, base in wanted:
                if room <= 0:
                    return report
                translated: Summary | None = None
                if edition.cfg.language != PERSIAN:
                    translated = texts.get(f"{article.id}:{edition.cfg.language}")
                    if translated is None or not translated.valid:
                        continue
                text = await self._text(
                    repos, edition, article, base, translated, urgent=self._urgent(article, ctx)
                )
                if text is None:
                    continue
                room -= 1
                reply_to = await self._reply_to(repos, edition, article)
                outcome = await self._publisher.post_text(
                    repos, ctx, edition.target, edition.channel, edition.key(article.id), text,
                    reply_to,
                )  # fmt: skip
                if outcome.status in (PostStatus.SENT, PostStatus.DRY_RUN):
                    report.sent[edition.cfg.id] = report.sent.get(edition.cfg.id, 0) + 1
                elif outcome.status is not None:
                    report.problems.append(f"{edition.cfg.id}: {outcome.status.value}")
                if outcome.stop:
                    break
        return report

    async def _open(
        self, repos: Repositories, ctx: RunContext, main: Target, report: EditionReport
    ) -> list[Edition]:
        """The channels that can be written to now. One wrong channel never stops the others."""
        editions: list[Edition] = []
        used = {main.key}
        for cfg in self.enabled:
            target = main
            name = ""
            try:
                if main.mode is PublishMode.MAIN:
                    chat = self._chats.get(cfg.id)
                    if chat is None:
                        raise PublishSetupError(f"{cfg.chat_env} is missing or not a chat id")
                    target = Target(PublishMode.MAIN, chat, edition=True)
                    if target.key in used:
                        raise PublishSetupError(f"{chat} is already the chat of another channel")
                    await self._publisher.check_channel(target)
                    used.add(target.key)
                    name = cfg.name
            except PublishSetupError as exc:
                report.problems.append(f"{cfg.id}: {exc}")
                await ctx.event(
                    repos, "error", "edition_setup_failed", channel=cfg.id, error=str(exc)[:200]
                )
                await repos.commit()
                continue
            language = cfg.language if target.edition else PERSIAN
            row = await self._publisher.channel_row(repos, ctx, target, name, language)
            editions.append(Edition(cfg, target, row))
        await repos.commit()
        return editions

    async def _articles(
        self, repos: Repositories, ctx: RunContext, main: Target
    ) -> list[tuple[Article, Summary]]:
        """What the main target got in the last hours, oldest first."""
        row = await self._publisher.channel_row(repos, ctx, main)
        status = PostStatus.DRY_RUN if main.mode is PublishMode.DRY_RUN else PostStatus.SENT
        since = ctx.now() - timedelta(hours=self._settings.lookback_hours)
        found = []
        for article_id in await repos.posts.recent_of_channel(row.id, status, since):
            article = await repos.articles.get(article_id)
            base = await repos.summaries.get(article.summary_id) if article else None
            if article is not None and base is not None:  # an original headline stays in the test
                found.append((article, base))
        return found

    async def _todo(
        self,
        repos: Repositories,
        ctx: RunContext,
        editions: Sequence[Edition],
        articles: Sequence[tuple[Article, Summary]],
    ) -> list[tuple[Edition, list[tuple[Article, Summary]]]]:
        out = []
        for edition in editions:
            wanted = [(a, s) for a, s in articles if self._wants(ctx, edition.cfg, a)]
            posts = await repos.posts.by_keys([edition.key(a.id) for a, _ in wanted])
            done = {k for k, p in posts.items() if p.status != PostStatus.FAILED.value}
            out.append((edition, [(a, s) for a, s in wanted if edition.key(a.id) not in done]))
        return out

    @staticmethod
    def _wants(ctx: RunContext, cfg: ChannelConfig, article: Article) -> bool:
        return (
            (not cfg.markets or article.market in cfg.markets)
            and not ctx.admin.market_off(article.market)
            and (article.importance_score or 0) >= cfg.min_importance
            and (article.confidence_score or 0) >= cfg.min_confidence
        )

    # ---------------------------------------------------------------- translations
    async def _translations(
        self,
        repos: Repositories,
        ctx: RunContext,
        todo: Sequence[tuple[Edition, list[tuple[Article, Summary]]]],
        report: EditionReport,
    ) -> dict[str, Summary]:
        """``<article>:<language>`` → its stored translation (accepted or refused)."""
        known: dict[str, Summary] = {}
        missing: dict[str, Work] = {}
        for edition, wanted in todo:
            language = edition.cfg.language
            if language == PERSIAN:
                continue
            for article, base in wanted:
                work = Work(article, base, language, self._cfg.languages.languages[language])
                if work.id in known or work.id in missing or await self._disputed(repos, article):
                    continue
                stored = await repos.summaries.translation(article.id, language, work.source_hash)
                if stored is not None:
                    known[work.id] = stored
                else:
                    missing[work.id] = work
        if not missing:
            return known
        waiting = list(missing.values())
        budget = Budget(min(self._settings.max_calls_per_run, await self._ai.allowance(repos, ctx)))
        while waiting and budget.fits(2):  # a translation is never kept without its check
            batch = waiting[: self._settings.texts_per_call]
            left = budget.left
            try:
                for summary in await self._translate(repos, ctx, budget, batch):
                    known[f"{summary.article_id}:{summary.language}"] = summary
                    if not summary.valid:
                        report.refused += 1
            except AIError as exc:  # nothing is stored: tried again in the next run
                report.problems.append(f"ai: {exc.status}: {str(exc)[:150]}")
                break
            finally:
                report.calls += left - budget.left
            waiting = waiting[len(batch) :]
        report.waiting = len(waiting)
        return known

    async def _translate(
        self, repos: Repositories, ctx: RunContext, budget: Budget, batch: Sequence[Work]
    ) -> list[Summary]:
        provider = self._ai.provider
        if provider is None:
            raise AIUnavailable("no AI")
        ids = list(dict.fromkeys(w.article.id for w in batch))
        payload = [
            {
                "id": w.id,
                "language": w.pack.name,
                "notes": w.pack.notes,
                "title": w.base.title,
                "summary": w.base.summary,
            }
            for w in batch
        ]
        reasons: dict[str, str] = {}
        drafts: dict[str, tuple[str, str]] = {}
        model = provider.model_for("translate")
        try:
            result = await self._ai.call(
                repos, ctx, budget, "translate", ids, lambda: provider.translate(payload)
            )
            model = result.usage.model
            for answer in result.data.translations:
                drafts.setdefault(answer.id, (answer.title, answer.summary))
        except (AIBudgetExhausted, AIUnavailable):
            raise
        except AIError as exc:  # blocked or unreadable: these texts would fail again
            reasons = {w.id: f"ai_error: {exc.status}" for w in batch}
        for work in batch:
            if work.id in reasons:
                continue
            draft = drafts.get(work.id)
            if draft is None:
                reasons[work.id] = "no_answer"
                continue
            reasons[work.id] = self._rules[work.language].check(
                (work.base.title, work.base.summary),
                *draft,
                finance=self._finance,
                max_growth=self._settings.max_growth,
            )
        passed = [w for w in batch if not reasons[w.id]]
        if passed:
            reasons |= await self._second_look(repos, ctx, budget, passed, drafts)
        stored = []
        for work in batch:
            title, summary = drafts.get(work.id, ("", ""))
            reason = reasons[work.id]
            stored.append(
                await repos.summaries.add(
                    Summary(
                        article_id=work.article.id,
                        language=work.language,
                        origin=SummaryOrigin.TRANSLATION.value,
                        prompt_version=provider.prompt_version("translate"),
                        model=model,
                        source_hash=work.source_hash,
                        title=title,
                        summary=summary,
                        event_type=work.article.event_type,
                        draft={"base_summary_id": work.base.id},
                        guard={"passed": not reason, "reason": reason},
                        valid=not reason,
                        created_at=ctx.now(),
                    )
                )
            )
            if reason:
                await ctx.event(
                    repos,
                    "warning",
                    "translation_refused",
                    article=work.article.id,
                    language=work.language,
                    reason=reason[:200],
                )
        await repos.commit()
        return stored

    async def _second_look(
        self,
        repos: Repositories,
        ctx: RunContext,
        budget: Budget,
        passed: Sequence[Work],
        drafts: Mapping[str, tuple[str, str]],
    ) -> dict[str, str]:
        """The AI check. No answer, or an unreadable one, is never a pass."""
        provider = self._ai.provider
        assert provider is not None
        payload = [
            {
                "id": w.id,
                "language": w.pack.name,
                "persian": {"title": w.base.title, "summary": w.base.summary},
                "translation": dict(zip(("title", "summary"), drafts[w.id], strict=True)),
            }
            for w in passed
        ]
        ids = list(dict.fromkeys(w.article.id for w in passed))
        try:
            result = await self._ai.call(
                repos,
                ctx,
                budget,
                "check_translation",
                ids,
                lambda: provider.check_translation(payload),
            )
        except (AIBudgetExhausted, AIUnavailable):
            raise
        except AIError as exc:
            return {w.id: f"ai_error: {exc.status}" for w in passed}
        verdicts = {v.id: v for v in reversed(result.data.translations)}
        reasons = {}
        for work in passed:
            verdict = verdicts.get(work.id)
            if verdict is None:
                reasons[work.id] = "ai_check: no verdict"
            elif not verdict.ok or verdict.problems:
                reasons[work.id] = f"ai_check: {'; '.join(verdict.problems)[:200]}"
        return reasons

    # ---------------------------------------------------------------- one post
    async def _disputed(self, repos: Repositories, article: Article) -> bool:
        story = await repos.stories.get(article.story_id)
        return story is not None and any(
            article.id in (c["a_article"], c["b_article"]) for c in story.contradictions
        )

    def _urgent(self, article: Article, ctx: RunContext) -> bool:
        return breaking.still(article.scores, ctx.now(), self._cfg.pipeline.breaking)

    async def _text(
        self,
        repos: Repositories,
        edition: Edition,
        article: Article,
        base: Summary,
        translated: Summary | None,
        *,
        urgent: bool,
    ) -> str | None:
        prefix = "" if edition.target.edition else f"🧪 {edition.cfg.name}"
        if edition.cfg.language == PERSIAN:
            text = await self._posts.persian(repos, article, breaking=urgent)
            return f"{esc(prefix)}\n\n{text}" if text and prefix else text
        assert translated is not None
        source = self._cfg.source(article.source_id)
        story = await repos.stories.get(article.story_id)
        event = self._cfg.events.get(article.event_type)
        market = self._cfg.markets.get(article.market)
        figures: dict[str, str] = {}
        if article.event_type in FIGURE_EVENTS:
            stored = (base.draft or {}).get("figures") or {}
            figures = figures_in(stored, edition.cfg.language)
        return render_edition(
            self._cfg.languages.languages[edition.cfg.language],
            icon=(event.icon if event else None) or (market.icon if market else ""),
            title=translated.title,
            summary=translated.summary,
            assets=article.assets or [],
            figures=figures,
            when=article.published_at,
            official=source is not None and source.is_official,
            confirmed=self._posts.confirmed(article),
            sources=story.independent_sources if story else 1,
            update=article.story_role == StoryRole.UPDATE.value,
            breaking=urgent,
            source_name=self._posts.source_name(article),
            url=self._posts.link(article),
            prefix=prefix,
            limit=self._cfg.pipeline.publish.message_limit,
        )

    async def _reply_to(
        self, repos: Repositories, edition: Edition, article: Article
    ) -> int | None:
        """An update hangs under this channel's own post of the story."""
        if article.story_role not in (StoryRole.UPDATE.value, StoryRole.CONTRADICTION.value):
            return None
        story = await repos.stories.get(article.story_id)
        if story is None:
            return None
        keys = [
            edition.key(int(e["article_id"]))
            for e in story.reports
            if e["article_id"] != article.id
        ]
        posts = await repos.posts.by_keys(keys)
        sent = [posts[k] for k in keys if k in posts and posts[k].message_ids]
        return int(sent[0].message_ids[0]) if sent else None
