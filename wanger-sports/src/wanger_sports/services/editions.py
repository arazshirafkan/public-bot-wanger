"""EDITIONS stage (Phase 7, spec C8 + multilingual): the extra channels of
``config/channels.yaml``.

An item reaches an extra channel only after the main edition published it (every check of the
main channel has passed); the route can only be stricter (``domain/routing.py``). A Persian
channel gets the very same post text. Another language gets a translation of the checked
Persian summary (AI ``localize``, a few items per call, a small per-run budget), checked by
``domain/localize.py`` (no new numbers, bounded length) and kept in ``summaries`` (language,
origin ``localize``): never translated twice, and a failed check is never published.

Each post goes through ``PublishService.publish_text`` (never twice), keyed
``edition:<channel>:<article>``. In ``test`` mode every edition goes to the test channel (so the
owner sees it first), in ``dry_run`` it is printed, in ``main`` it goes to the channel's chat
(from its ``chat_env`` variable). Paused (/pause) → nothing.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from wanger_sports.ai.provider import AIError, AIProvider
from wanger_sports.config.models import AppConfig, ChannelRoute
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import AIRun, Article, PublishedPost, Summary
from wanger_sports.domain import localize as loc
from wanger_sports.domain.chatref import ChatRef
from wanger_sports.domain.enums import PublishMode
from wanger_sports.domain.normalize import url_policy
from wanger_sports.domain.routing import ItemFacts, matches
from wanger_sports.domain.urls import clean_link
from wanger_sports.formatting.templates_i18n import render_localized_post
from wanger_sports.services.ai_stage import daily_quota, quota_day_start
from wanger_sports.services.context import RunContext
from wanger_sports.services.publish import PublishService, Target

log = logging.getLogger("wanger_sports.editions")


@dataclass(slots=True)
class EditionsReport:
    posts: dict[str, int] = field(default_factory=dict)
    localized: int = 0
    rejected: int = 0
    calls: int = 0
    skipped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "posts": self.posts,
            "localized": self.localized,
            "rejected": self.rejected,
            "calls": self.calls,
            **({"skipped": self.skipped} if self.skipped else {}),
        }


@dataclass(slots=True)
class _Pending:
    route: ChannelRoute
    target: Target
    key: str
    post: PublishedPost
    article: Article


def edition_target(mode: PublishMode, main: Target, chat: ChatRef | None) -> Target | None:
    """Where a channel's posts go in this mode (None: nowhere)."""
    if mode is PublishMode.DRY_RUN:
        return Target(PublishMode.DRY_RUN, None)
    if mode is PublishMode.TEST:
        return main  # the test channel: the owner reads every edition there first
    return None if chat is None else Target(PublishMode.MAIN, chat)


class EditionsService:
    def __init__(
        self,
        config: AppConfig,
        publisher: PublishService,
        provider: AIProvider | None,
        chats: Mapping[str, ChatRef],
    ) -> None:
        self._cfg = config
        self._e = config.pipeline.editions
        self._publisher = publisher
        self._ai = provider
        self._chats = chats  # channel id → chat, read from each channel's chat_env

    @property
    def active(self) -> bool:
        return self._e.enabled and any(c.enabled for c in self._cfg.channels.channels)

    async def run(
        self, repos: Repositories, ctx: RunContext, main: Target, *, paused: bool = False
    ) -> EditionsReport:
        report = EditionsReport()
        if not self.active:
            return report
        if paused:
            report.skipped = "paused"
            return report
        channel = await repos.channels.by_key(main.key)
        if channel is None:
            return report
        now = ctx.now()
        sent = await repos.posts.sent_articles(  # this run's own posts included
            channel.id, now - timedelta(hours=self._e.lookback_hours), now + timedelta(seconds=1)
        )
        pending: list[_Pending] = []
        for route in self._cfg.channels.channels:
            target = edition_target(main.mode, main, self._chats.get(route.id))
            if target is None or not route.enabled:
                continue
            for post, article in sent:
                if not matches(route, self._facts(article)):
                    continue
                key = f"edition:{route.id}:{article.id}"
                if await self._done(repos, ctx, target, key):
                    continue
                pending.append(_Pending(route, target, key, post, article))
        if not pending:
            return report
        texts = await self._texts(repos, ctx, pending, report)
        budget = self._e.max_posts_per_run
        for item in pending:
            if budget <= 0:
                break
            text = texts.get((item.route.language, item.article.id))
            if text is None:
                continue
            outcome = await self._publisher.publish_text(repos, ctx, item.target, item.key, text)
            report.posts[item.route.id] = report.posts.get(item.route.id, 0) + 1
            budget -= 1
            if outcome in ("failed", "rate_limited"):
                break
        return report

    @staticmethod
    def _facts(article: Article) -> ItemFacts:
        return ItemFacts(
            sport=article.sport,
            competition=article.competition,
            event_type=article.event_type,
            importance=article.importance_score or 0,
            confidence=article.confidence_score or 0,
            breaking=bool((article.scores or {}).get("breaking")),
        )

    async def _done(self, repos: Repositories, ctx: RunContext, target: Target, key: str) -> bool:
        if target.mode is PublishMode.DRY_RUN:
            marker = f"editions.preview:{key}"
            if await repos.settings.get(marker):
                return True
            await repos.settings.set(marker, ctx.now().isoformat(), ctx.now())
            return False
        channel = await repos.channels.by_key(target.key)
        return channel is not None and await repos.posts.get(f"{key}:{channel.id}") is not None

    # ---------------------------------------------------------------- texts
    async def _texts(
        self,
        repos: Repositories,
        ctx: RunContext,
        pending: Sequence[_Pending],
        report: EditionsReport,
    ) -> dict[tuple[str, int], str]:
        texts: dict[tuple[str, int], str] = {}
        wanted: dict[str, dict[int, Article]] = {}
        for item in pending:
            lang = item.route.language
            if lang == "fa":
                if item.post.text:
                    texts[("fa", item.article.id)] = item.post.text
                continue
            stored = await repos.summaries.localized(item.article.id, lang)
            if stored is not None:
                if stored.valid:
                    texts[(lang, item.article.id)] = self._render(item.article, stored, lang)
                continue
            wanted.setdefault(lang, {})[item.article.id] = item.article
        for language, articles in wanted.items():
            fresh = await self._localize(repos, ctx, language, list(articles.values()), report)
            for article_id, summary in fresh.items():
                if summary.valid:
                    texts[(language, article_id)] = self._render(
                        articles[article_id], summary, language
                    )
        return texts

    def _render(self, article: Article, summary: Summary, language: str) -> str:
        source = self._cfg.source(article.source_id)
        return render_localized_post(
            language=language,
            title=summary.title,
            summary=summary.summary,
            source_name=source.name if source else article.source_id,
            url=clean_link(article.url, url_policy(self._cfg.pipeline.dedup)),
            breaking=bool((article.scores or {}).get("breaking")),
            limit=self._cfg.pipeline.publish.message_limit,
        )

    async def _localize(
        self,
        repos: Repositories,
        ctx: RunContext,
        language: str,
        articles: Sequence[Article],
        report: EditionsReport,
    ) -> dict[int, Summary]:
        out: dict[int, Summary] = {}
        if self._ai is None:
            return out
        ai = self._cfg.pipeline.ai
        size = self._e.localize_items_per_call
        for start in range(0, len(articles), size):
            if report.calls >= self._e.localize_calls_per_run:
                break
            used = await repos.ai_runs.count_since(
                quota_day_start(ctx.now(), ai.quota_reset_timezone)
            )
            if used >= await daily_quota(repos, ai):
                report.skipped = "daily_quota"
                break
            chunk = articles[start : start + size]
            items, persian = [], {}
            for article in chunk:
                fa = await repos.summaries.get(article.summary_id)
                if fa is None or not fa.valid:
                    continue
                persian[article.id] = fa
                items.append(
                    {
                        "id": str(article.id),
                        "title_fa": fa.title,
                        "summary_fa": fa.summary,
                        "source_title": article.title_original,
                    }
                )
            if not items:
                continue
            report.calls += 1
            record = AIRun(
                run_id=ctx.run_id,
                provider=self._ai.name,
                model=self._ai.model_for("localize"),
                operation="localize",
                prompt_version=self._ai.prompt_version("localize"),
                article_ids=[int(i["id"]) for i in items],
                started_at=ctx.now(),
            )
            try:
                result = await self._ai.localize(items, language=language)
            except AIError as exc:
                record.status = exc.status
                record.error = str(exc)[:2000]
                record.finished_at = ctx.now()
                await repos.ai_runs.add(record)
                await repos.commit()
                log.warning("localize_failed", extra={"error": type(exc).__name__})
                break
            record.status = "ok"
            record.response_excerpt = result.raw[:4000]
            usage = result.usage
            record.model = usage.model
            record.input_tokens = usage.input_tokens
            record.output_tokens = usage.output_tokens
            record.thinking_tokens = usage.thinking_tokens
            record.cost_usd = usage.cost_usd
            record.finished_at = ctx.now()
            await repos.ai_runs.add(record)
            answers = {a.id: a for a in result.data.articles}
            for article in chunk:
                answer = answers.get(str(article.id))
                fa = persian.get(article.id)
                if answer is None or fa is None:
                    continue
                problem = loc.check(
                    answer.title,
                    answer.summary,
                    allowed_text=" ".join(
                        [fa.title, fa.summary, article.title_original, article.description_original]
                    ),
                    max_title=self._e.max_title_chars,
                    max_summary=self._e.max_summary_chars,
                )
                summary = await repos.summaries.add(
                    Summary(
                        article_id=article.id,
                        language=language,
                        origin="localize",
                        prompt_version=record.prompt_version,
                        model=record.model,
                        source_hash=hashlib.sha256(
                            f"{fa.id}:{fa.title}:{fa.summary}".encode()
                        ).hexdigest(),
                        title=answer.title,
                        summary=answer.summary,
                        key_points=[],
                        event_type=article.event_type,
                        draft={"from_summary": fa.id},
                        insufficient=False,
                        guard={"localize_check": problem or "passed"},
                        valid=not problem,
                        created_at=ctx.now(),
                    )
                )
                out[article.id] = summary
                if problem:
                    report.rejected += 1
                    await ctx.event(
                        repos, "warning", "localize_rejected", article=article.id, why=problem
                    )
                else:
                    report.localized += 1
            await repos.commit()
        return out
