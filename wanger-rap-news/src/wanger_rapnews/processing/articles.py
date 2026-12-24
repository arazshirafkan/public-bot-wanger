"""The article job (Phase 2, spec §11; docs/DECISIONS.md D-18 … D-20, D-25, D-26): one
public-source item → a short summary for the channel of its language (its ``scene``: Persian
for the Persian channel, Russian for the Russian one), or a human.

Cost order (spec §9): exact dedup → near dedup → the relevance rules → the rule classifier →
AI. The AI is asked only what the rules cannot decide: the relevance of an unsure item (its
classification is reused for the scores, never asked twice), the summary and its verification,
and — for a source not in Persian, whose words the keyword lists may miss — the sensitive check.
COPY uses no AI: the source's own headline, the limited excerpt and the link.

Two short transactions around the AI calls, like the channel-post pipeline; the second writes
only while the article is still ``processing`` (an admin's /reject meanwhile wins).

Only a headline, a short summary, a limited verbatim excerpt and the link are ever published;
``content`` (a page's body) is AI input only and never leaves the bot (D-18).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from wanger_rapnews.ai.provider import (
    AIBlocked,
    AIBudgetExhausted,
    AIFailed,
    AIUnavailable,
    ClassifyOutput,
)
from wanger_rapnews.ai.service import AIService
from wanger_rapnews.ai.terminology import TerminologyService
from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.destinations import destination_for
from wanger_rapnews.enums import (
    ArticleOrigin,
    ArticleStatus,
    JobKind,
    Mode,
    Reliability,
    SourceScope,
)
from wanger_rapnews.ports import Clock, EventsPort
from wanger_rapnews.processing.classify import Classification, Classifier
from wanger_rapnews.processing.dedup import find_article_duplicate, fingerprint
from wanger_rapnews.processing.pipeline import AUTO_PUBLISH_OFF
from wanger_rapnews.processing.relevance import RelevanceFilter, RuleResult
from wanger_rapnews.processing.review_levels import (
    REVIEW_LEVELS_KEY,
    apply_level,
    auto_approve_moment,
    item_categories,
    level_for,
    semi_review,
)
from wanger_rapnews.processing.transform import (
    AI_BUDGET,
    AI_FAILED,
    Transformed,
    Transformer,
)
from wanger_rapnews.processing.verification import (
    STREAM_NUMBERS,
    cap_for,
    decide,
    has_stream_numbers,
)
from wanger_rapnews.sources.articles import excerpt
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Source, Summary, Translation
from wanger_rapnews.storage.repositories import Repos
from wanger_rapnews.workers.errors import Deferred, RetryLater

log = logging.getLogger("wanger_rapnews.articles")

#: review reasons of articles (Persian labels in bot/texts.py; STREAM_NUMBERS, golden rule 10,
#: is in processing/verification.py). FOREIGN_LANGUAGE: without an AI text the source's own
#: headline would be published, and it is not in the channel's language
FOREIGN_LANGUAGE = "foreign_language"
SENSITIVE_AI = "sensitive_ai"
SENSITIVE_UNCHECKED = "sensitive_unchecked"
RELEVANCE_UNSURE = "relevance_unsure"


def article_text(article: Article) -> str:
    """The AI's input: headline, description and (when kept) the page's body — never
    published (D-18)."""
    parts = (article.title, article.description, article.content)
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def rules_text(article: Article) -> str:
    """What the relevance rules read: the headline, the description and the tags (a body's
    side notes and "related articles" would make every page look relevant)."""
    return "\n".join([article.title, article.description, " ".join(article.tags or [])])


def article_reliability(
    article: Article, source: Source | None, default: Reliability
) -> Reliability:
    if source is not None:
        return Reliability(source.reliability)
    raw = (article.meta or {}).get("reliability")
    try:
        return Reliability(str(raw)) if raw else default
    except ValueError:
        return default


def article_review_reasons(
    *,
    manual: bool,
    require_review: bool,
    destination: DestinationConfig,
    sensitive: Mapping[str, Sequence[str]],
    transformed: Transformed,
    extra: Sequence[str] = (),
) -> list[str]:
    """Why a human must look first (empty → publish). Safety reasons are never optional; an
    admin's own /publish skips only the channel's score gates and auto-publish switch."""
    reasons = [f"sensitive:{topic}" for topic in sensitive]
    if require_review:
        reasons.append("require_review")
    reasons.extend(transformed.review_reasons)
    reasons.extend(extra)
    if not manual:
        scores = transformed.scores or {}
        if "confidence" in scores and scores["confidence"] < destination.minimum_confidence:
            reasons.append("below_confidence")
        if "importance" in scores and scores["importance"] < destination.minimum_importance:
            reasons.append("below_importance")
        if not destination.auto_publish:
            reasons.append(AUTO_PUBLISH_OFF)
    return list(dict.fromkeys(reasons))


async def enqueue_article_publish(
    repos: Repos, article_id: uuid.UUID, now: datetime, attempts: int
) -> None:
    key = f"article_publish:{article_id}"
    if not await repos.jobs.enqueue(
        key=key,
        kind=JobKind.ARTICLE_PUBLISH.value,
        post_id=None,
        article_id=article_id,
        now=now,
        max_attempts=attempts,
    ):
        await repos.jobs.reset(key, now, max_attempts=attempts)


def is_manual(article: Article) -> bool:
    """An admin's ``/publish``: a new link, or a known one the bot had left out (``meta``)."""
    return article.origin == ArticleOrigin.MANUAL.value or bool((article.meta or {}).get("manual"))


async def enqueue_article(
    repos: Repos, article_id: uuid.UUID, now: datetime, attempts: int, *, again: bool = False
) -> bool:
    """The processing job of a stored article (``again``: an admin's /retry of an article
    that failed before publishing)."""
    key = f"article:{article_id}"
    queued = await repos.jobs.enqueue(
        key=key,
        kind=JobKind.ARTICLE.value,
        post_id=None,
        article_id=article_id,
        now=now,
        max_attempts=attempts,
    )
    if not queued and again:
        queued = await repos.jobs.reset(key, now, max_attempts=attempts)
    return queued


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the first transaction read, for the AI step outside it."""

    text: str
    rules: str
    language: str | None
    #: D-26: the channel's language — what the text is written in and where it goes
    scene: str
    classification: Classification
    relevance: RuleResult
    mode: Mode
    reliability: Reliability
    require_review: bool
    manual: bool
    destination: DestinationConfig
    description: str
    title: str
    paywalled: bool
    snippet_limit: int | None


class ArticlePipeline:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        classifier: Classifier,
        transformer: Transformer,
        ai: AIService,
        relevance: RelevanceFilter,
        terms: TerminologyService,
        events: EventsPort | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._classifier = classifier
        self._transformer = transformer
        self._ai = ai
        self._relevance = relevance
        self._terms = terms
        #: Phase 3 (D-29, D-31): events and semantic duplicates (posts and articles alike)
        self._events = events

    def _mode(self, source: Source | None, manual: bool, destination: DestinationConfig) -> Mode:
        if source is not None and source.mode:
            return Mode(source.mode)
        if manual and self._cfg.pipeline.articles.manual_mode is not None:
            return self._cfg.pipeline.articles.manual_mode
        return destination.default_mode

    async def process(self, article_id: uuid.UUID) -> str:
        prepared = await self._prepare(article_id)
        if isinstance(prepared, str):
            return prepared
        relevance, precomputed = await self._relevance_step(article_id, prepared)
        if relevance.verdict == "irrelevant":
            return await self._leave_out(article_id, relevance)
        extra: list[str] = []
        if relevance.verdict == "review":
            extra.append(RELEVANCE_UNSURE)
        # Phase 3: an article about news already in the channel (a post or another site) is a
        # semantic duplicate — before its summary costs an AI call
        if self._events is not None and await self._events.join("article", article_id):
            return "duplicate:semantic"
        transformed = await self._transform(article_id, prepared, precomputed)
        return await self._decide(article_id, prepared, relevance, transformed, extra)

    # ---------------------------------------------------------------- step 1: rules
    async def _prepare(self, article_id: uuid.UUID) -> _Prepared | str:
        now = self._clock.now()
        cfg = self._cfg.pipeline
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None:
                return "missing"
            if article.status not in (
                ArticleStatus.RECEIVED.value,
                ArticleStatus.PROCESSING.value,  # a crash, a wait for the AI budget, a retry
            ):
                return f"skip:{article.status}"
            manual = is_manual(article)
            source = await repos.sources.get(article.source_id) if article.source_id else None
            if source is not None and not source.active and not manual:
                article.status = ArticleStatus.REJECTED.value
                article.status_reason = "the source was removed"
                article.processed_at = now
                article.updated_at = now
                await repos.logs.add("source_removed", now, article_id=article.id)
                return "source_removed"
            # D-26: the channel of its source's language; an admin's /publish keeps its own
            scene = self._cfg.languages.code(
                article.scene if manual or source is None else source.scene
            )
            target = await destination_for(repos, self._cfg, scene)
            if target is None:  # nothing is written for a channel that does not exist
                raise Deferred(cfg.articles.no_destination_retry_minutes * 60, "no_destination")
            article.scene = scene
            article.status = ArticleStatus.PROCESSING.value
            article.updated_at = now
            dest_cfg = target.settings
            fp = fingerprint(f"{article.title}\n{article.description}", [], drop=(), cfg=cfg.dedup)
            article.content_hash = fp.content_hash
            article.simhash = fp.simhash
            article.token_count = fp.token_count
            article.normalized_text = fp.normalized_text
            duplicate = await find_article_duplicate(repos, article.id, fp, now, cfg.dedup, scene)
            if duplicate is not None:
                article.status = ArticleStatus.IGNORED_DUPLICATE.value
                article.duplicate_of = duplicate.of
                article.duplicate_info = duplicate.as_dict()
                article.status_reason = f"{duplicate.level} duplicate"
                article.processed_at = now
                await repos.logs.add(
                    "duplicate", now, article_id=article.id, match=duplicate.as_dict()
                )
                if self._events is not None:  # Phase 3: one more source of the original's event
                    await self._events.join_copy(
                        repos, "article", article.id, duplicate.of, duplicate.level
                    )
                return f"duplicate:{duplicate.level}"
            text = article_text(article)
            classification = self._classifier.classify(text)
            article.classification = classification.as_dict()
            language = article.language or classification.language
            rules = rules_text(article)
            scope = (
                SourceScope(source.scope)
                if source is not None and not manual
                else SourceScope.DEDICATED  # the admin chose it: no relevance filter
            )
            relevance = self._relevance.rules(rules, language, scope, scene)
            mode = self._mode(source, manual, dest_cfg)
            reliability = article_reliability(article, source, cfg.sources.defaults.reliability)
            limit = (article.meta or {}).get("snippet_limit")
            await repos.logs.add(
                "article_classified",
                now,
                article_id=article.id,
                mode=mode.value,
                relevance=relevance.reason,
                sensitive=sorted(classification.sensitive) or None,
                categories=sorted(classification.categories) or None,
                language=language,
                scene=scene,
            )
            return _Prepared(
                text=text,
                rules=rules,
                language=language,
                scene=scene,
                classification=classification,
                relevance=relevance,
                mode=mode,
                reliability=reliability,
                require_review=bool(source.require_review) if source is not None else False,
                manual=manual,
                destination=dest_cfg,
                description=article.description,
                title=article.title,
                paywalled=article.paywalled,
                snippet_limit=int(limit) if isinstance(limit, int) else None,
            )

    # ---------------------------------------------------------------- step 2: relevance
    async def _relevance_step(
        self, article_id: uuid.UUID, p: _Prepared
    ) -> tuple[RuleResult, ClassifyOutput | None]:
        """The rules decide what they can; an unsure item is the AI's call (its answer also
        gives the scores), and without an AI the no-AI rule decides (D-19)."""
        if p.relevance.final:
            return p.relevance, None
        why_not = await self._ai.usable()
        if why_not == "budget":
            raise Deferred(self._cfg.pipeline.ai.budget_retry_minutes * 60, AI_BUDGET)
        if why_not is not None:
            return self._relevance.without_ai(p.relevance), None
        provider = self._ai.provider
        source_text = p.text[: self._cfg.pipeline.ai.max_input_chars]
        try:
            scored = await self._ai.run(
                "classify",
                None,
                lambda: provider.classify(source_text, scene=p.scene),
                article_id=article_id,
            )
        except AIBudgetExhausted:
            raise Deferred(self._cfg.pipeline.ai.budget_retry_minutes * 60, AI_BUDGET) from None
        except AIUnavailable:
            return self._relevance.without_ai(p.relevance), None
        except AIBlocked:
            result = RuleResult("review", "ai_blocked", p.relevance.signals, final=True)
            return result, None
        except AIFailed:
            raise RetryLater(
                AI_FAILED, delay=self._cfg.pipeline.articles.ai_retry_minutes * 60
            ) from None
        return self._relevance.with_ai(p.relevance, scored.is_rap_news, scored.confidence), scored

    async def _leave_out(self, article_id: uuid.UUID, relevance: RuleResult) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None or article.status != ArticleStatus.PROCESSING.value:
                return "stale"
            article.status = ArticleStatus.IGNORED_IRRELEVANT.value
            article.status_reason = relevance.reason
            article.relevance = relevance.as_dict()
            article.processed_at = now
            article.updated_at = now
            await repos.logs.add("irrelevant", now, article_id=article.id, reason=relevance.reason)
        return "irrelevant"

    # ---------------------------------------------------------------- step 3: the text
    async def _transform(
        self, article_id: uuid.UUID, p: _Prepared, precomputed: ClassifyOutput | None
    ) -> Transformed:
        cfg = self._cfg.pipeline
        if not p.mode.uses_ai:
            return Transformed(mode_used=Mode.COPY)
        if await self._ai.usable() == "budget":
            raise Deferred(cfg.ai.budget_retry_minutes * 60, AI_BUDGET)
        glossary = await self._terms.glossary_for(p.text, p.scene)
        transformed = await self._transformer.run(
            post_id=None,
            mode=p.mode,
            text=p.text,
            classification=p.classification,
            article_id=article_id,
            glossary=glossary,
            source=p.reliability.value,
            cap=cap_for(p.reliability),
            precomputed=precomputed,
            summary_only=cfg.articles.summary_max_chars,
            language=p.scene,
        )
        if AI_BUDGET in transformed.review_reasons:
            raise Deferred(cfg.ai.budget_retry_minutes * 60, AI_BUDGET)
        if AI_FAILED in transformed.review_reasons:
            raise RetryLater(AI_FAILED, delay=cfg.articles.ai_retry_minutes * 60)
        return transformed

    async def _sensitive_ai(
        self, article_id: uuid.UUID, text: str
    ) -> tuple[list[str], dict[str, Any] | None]:
        """D-25: the AI's look for sensitive topics (golden rule 8) in a text the Persian
        keyword lists may not cover. Not answered → a human looks."""
        if await self._ai.usable() is not None:
            return [SENSITIVE_UNCHECKED], None
        provider = self._ai.provider
        source_text = text[: self._cfg.pipeline.ai.max_input_chars]
        try:
            found = await self._ai.run(
                "detect_sensitive_content",
                None,
                lambda: provider.detect_sensitive_content(source_text),
                article_id=article_id,
            )
        except (AIUnavailable, AIFailed):
            return [SENSITIVE_UNCHECKED], None
        info = {
            "sensitive": found.sensitive,
            "topics": [str(t)[:40] for t in found.topics][:5],
            "reason": found.reason[:200],
        }
        return ([SENSITIVE_AI] if found.sensitive else []), info

    def _needs_sensitive_ai(self, language: str | None) -> bool:
        match self._cfg.pipeline.ai.sensitive_check:
            case "always":
                return True
            case "non_persian":
                return language != "fa"
            case _:
                return False

    # ---------------------------------------------------------------- step 4: the gate
    async def _decide(
        self,
        article_id: uuid.UUID,
        p: _Prepared,
        relevance: RuleResult,
        transformed: Transformed,
        extra: list[str],
    ) -> str:
        cfg = self._cfg.pipeline
        sensitive = dict(p.classification.sensitive)
        shown = p.title
        if transformed.text:
            shown = f"{transformed.headline or ''}\n{transformed.text}"
            # the output is checked by the same keyword lists (Persian, English, Russian)
            for topic, words in self._classifier.classify(shown).sensitive.items():
                sensitive.setdefault(topic, words)
        if not transformed.text and p.language != p.scene:
            extra.append(FOREIGN_LANGUAGE)  # COPY (or no AI text) would show a foreign headline
        if transformed.text and has_stream_numbers(p.classification, shown):
            extra.append(STREAM_NUMBERS)
        reasons = article_review_reasons(
            manual=p.manual,
            require_review=p.require_review,
            destination=p.destination,
            sensitive=sensitive,
            transformed=transformed,
            extra=extra,
        )
        ai_sensitive: dict[str, Any] | None = None
        if not reasons and self._needs_sensitive_ai(p.language):
            found, ai_sensitive = await self._sensitive_ai(article_id, p.text)
            reasons.extend(found)
        verification = transformed.verification or decide(
            p.classification, None, cap=cap_for(p.reliability)
        )
        quote = excerpt(
            p.description,
            title=p.title,
            language=p.language,
            destination_language=p.scene,
            paywalled=p.paywalled,
            snippet_limit=p.snippet_limit,
            cfg=cfg.articles,
        )
        now = self._clock.now()
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None or article.status != ArticleStatus.PROCESSING.value:
                return "stale"  # an admin decided meanwhile
            await self._audit(repos, article, transformed, now, p.scene)
            article.relevance = relevance.as_dict()
            article.mode_used = (transformed.mode_used if transformed.text else Mode.COPY).value
            article.verification = verification.value
            output = dict(transformed.ai_output or {})
            if ai_sensitive is not None:
                output["sensitive_check"] = ai_sensitive
            article.ai_output = output or None
            article.scores = transformed.scores
            article.excerpt = quote
            article.processed_at = now
            article.updated_at = now
            # Phase 5 (D-42): the review level of its categories — not for an admin's own
            # /publish (a human already chose it; the safety reasons above still apply)
            semi = False
            if not p.manual:
                level, category = level_for(
                    item_categories(article.classification, transformed.categories, cfg.review),
                    cfg.review,
                    await repos.settings.get(REVIEW_LEVELS_KEY, None),
                )
                reasons, semi = apply_level(reasons, level, category)
            article.auto_approve_at = None
            if reasons:
                article.status = ArticleStatus.PENDING_REVIEW.value
                article.status_reason = ", ".join(reasons)
                review: dict[str, Any] = {
                    "reasons": reasons,
                    "mode_requested": p.mode.value,
                    "since": now.isoformat(),
                }
                if semi:  # published at this moment unless an admin decides first
                    article.auto_approve_at = auto_approve_moment(now, cfg.review)
                    review = semi_review(review, article.auto_approve_at)
                article.review = review
                await repos.logs.add(
                    "pending_review", now, article_id=article.id, reasons=reasons,
                    semi=semi or None,
                )  # fmt: skip
                return "pending_review"
            article.status = ArticleStatus.APPROVED.value
            article.status_reason = None
            await enqueue_article_publish(repos, article.id, now, cfg.publish.max_attempts)
            await repos.logs.add(
                "approved", now, article_id=article.id, mode=article.mode_used,
                verification=verification.value,
            )  # fmt: skip
            return "approved"

    async def _audit(
        self,
        repos: Repos,
        article: Article,
        transformed: Transformed,
        now: datetime,
        language: str,
    ) -> None:
        """Every AI text with its model and prompt version (spec §6, D-24)."""
        provider = self._ai.provider.name
        for operation, call in transformed.calls:
            output = call.output
            if operation == "translate":
                await repos.ai_texts.add_translation(
                    Translation(
                        article_id=article.id,
                        source_language=getattr(output, "source_language", None),
                        target_language=language,
                        text=str(getattr(output, "text", "")),
                        provider=provider,
                        model=call.model,
                        prompt_version=call.prompt_version,
                        created_at=now,
                    )
                )
            elif operation in ("summarize", "rewrite"):
                body = getattr(output, "summary", None) or getattr(output, "text", "")
                await repos.ai_texts.add_summary(
                    Summary(
                        article_id=article.id,
                        kind=operation,
                        language=language,
                        headline=str(getattr(output, "headline", ""))[:300],
                        text=str(body),
                        postcheck={"problems": transformed.postcheck},
                        provider=provider,
                        model=call.model,
                        prompt_version=call.prompt_version,
                        created_at=now,
                    )
                )
