"""The processing job (spec §5, in cost order): normalize → exact dedup → near dedup → rule
classification → transform by mode (AI only outside COPY) → review gate → publish queue.

Two short transactions around the (possibly slow) AI step; the second one is a
compare-and-set on ``content_version``, so a result computed for a text that has since been
edited is thrown away (the edit queued its own job).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.ai.terminology import TerminologyService
from wanger_rapnews.channel_settings import DestinationConfig, SourceSettings, effective_mode
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.destinations import destination_for
from wanger_rapnews.enums import JobKind, Mode, PostStatus
from wanger_rapnews.ports import Clock, EventsPort
from wanger_rapnews.processing.classify import Classification, Classifier
from wanger_rapnews.processing.dedup import find_duplicate, fingerprint
from wanger_rapnews.processing.review_levels import (
    REVIEW_LEVELS_KEY,
    apply_level,
    auto_approve_moment,
    item_categories,
    level_for,
    semi_review,
)
from wanger_rapnews.processing.transform import Transformed, Transformer
from wanger_rapnews.processing.verification import STREAM_NUMBERS, cap_for, has_stream_numbers
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.repositories import Repos
from wanger_rapnews.workers.errors import Deferred

log = logging.getLogger("wanger_rapnews.pipeline")

AUTO_PUBLISH_OFF = "auto_publish_off"


def review_reasons(
    *,
    source: SourceSettings,
    destination: DestinationConfig,
    classification: Classification,
    transformed: Transformed,
) -> list[str]:
    """Why a human must look first (empty → publish). Safety reasons are never optional."""
    reasons: list[str] = []
    for topic in classification.sensitive:
        reasons.append(f"sensitive:{topic}")
    if source.require_review:
        reasons.append("require_review")
    reasons.extend(transformed.review_reasons)
    if transformed.text and has_stream_numbers(
        classification, f"{transformed.headline or ''}\n{transformed.text}"
    ):
        reasons.append(STREAM_NUMBERS)  # golden rule 10; COPY keeps the source's own words
    scores = transformed.scores or {}
    if "confidence" in scores and scores["confidence"] < destination.minimum_confidence:
        reasons.append("below_confidence")
    if "importance" in scores and scores["importance"] < destination.minimum_importance:
        reasons.append("below_importance")
    if not destination.auto_publish:
        reasons.append(AUTO_PUBLISH_OFF)
    return reasons


async def enqueue_publish(
    repos: Repos, post_id: uuid.UUID, version: int, now: datetime, attempts: int
) -> None:
    key = f"publish:{post_id}:v{version}"
    if not await repos.jobs.enqueue(
        key=key,
        kind=JobKind.PUBLISH.value,
        post_id=post_id,
        now=now,
        max_attempts=attempts,
        details={"version": version},
    ):
        await repos.jobs.reset(key, now, max_attempts=attempts)


class Pipeline:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        classifier: Classifier,
        transformer: Transformer,
        terms: TerminologyService | None = None,
        events: EventsPort | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._classifier = classifier
        self._transformer = transformer
        #: Phase 2 (D-23): the channel's terms in AI modes
        self._terms = terms
        #: Phase 3 (D-29, D-31): events and semantic duplicates
        self._events = events

    async def process(self, post_id: uuid.UUID) -> str:
        now = self._clock.now()
        cfg = self._cfg.pipeline
        async with self._db.tx() as repos:
            post = await repos.posts.get_for_update(post_id)
            if post is None:
                return "missing"
            if post.processing_status not in (
                PostStatus.RECEIVED.value,
                PostStatus.PROCESSING.value,  # a crash during the last run
            ):
                return f"skip:{post.processing_status}"
            version = post.content_version
            post.processing_status = PostStatus.PROCESSING.value
            post.updated_at = now
            source = await repos.channels.by_chat_id(post.chat_id)
            source_settings = SourceSettings.of(
                await repos.channels.source_settings(source.id) if source else None,
                cfg.defaults.source,
            )
            # D-26: the post is for the channel of its source's language
            scene = self._cfg.languages.code(source_settings.scene)
            post.scene = scene
            target = await destination_for(repos, self._cfg, scene)
            if target is None:  # D-51: like an article, nothing is written or asked of the AI
                raise Deferred(cfg.telegram.no_destination_retry_minutes * 60, "no_destination")
            waited = now - post.created_at
            if post.processed_at is None and waited > timedelta(hours=cfg.telegram.max_wait_hours):
                # D-51: it waited too long for its channel — a new channel gets no old news
                post.processing_status = PostStatus.REJECTED.value
                post.status_reason = "too old when first processed"
                post.processed_at = now
                await repos.logs.add(
                    "too_old", now, post_id=post.id, hours=round(waited.total_seconds() / 3600, 1)
                )
                return "too_old"
            destination_settings = (
                target.settings
                if target is not None
                else DestinationConfig.of(None, cfg.defaults.destination)
            )
            text = post_text(post)
            media_ids: Sequence[str] = [
                str(m["file_unique_id"]) for m in post.media or [] if m.get("file_unique_id")
            ]
            drop = [post.chat_username or "", source.username if source and source.username else ""]
            fp = fingerprint(text, media_ids, drop=drop, cfg=cfg.dedup)
            post.content_hash = fp.content_hash
            post.simhash = fp.simhash
            post.token_count = fp.token_count
            post.normalized_text = fp.normalized_text
            duplicate = await find_duplicate(repos, post.id, fp, now, cfg.dedup, scene)
            if duplicate is not None:
                post.processing_status = PostStatus.IGNORED_DUPLICATE.value
                post.duplicate_of = duplicate.of
                post.duplicate_info = duplicate.as_dict()
                post.status_reason = f"{duplicate.level} duplicate"
                post.processed_at = now
                await repos.logs.add("duplicate", now, post_id=post.id, match=duplicate.as_dict())
                if self._events is not None:  # Phase 3: one more source of the original's event
                    await self._events.join_copy(
                        repos, "post", post.id, duplicate.of, duplicate.level
                    )
                return f"duplicate:{duplicate.level}"
            classification = self._classifier.classify(text)
            post.classification = classification.as_dict()
            mode = effective_mode(source_settings, destination_settings)
            if not text.strip() and not (post.media and source_settings.preserve_media):
                post.processing_status = PostStatus.IGNORED_UNSUPPORTED.value
                post.status_reason = "nothing to publish (no text, media turned off)"
                post.processed_at = now
                await repos.logs.add("nothing_to_publish", now, post_id=post.id)
                return "nothing"
            await repos.logs.add(
                "classified",
                now,
                post_id=post.id,
                mode=mode.value,
                sensitive=sorted(classification.sensitive) or None,
                categories=sorted(classification.categories) or None,
                relevance=classification.relevance_score,
                tokens=fp.token_count,
            )
        # Phase 3: the same news by meaning (another channel, or a site) is not posted twice —
        # decided before any AI text is written for it
        if self._events is not None and await self._events.join("post", post_id):
            return "duplicate:semantic"
        glossary = ""
        if mode.uses_ai and self._terms is not None:
            glossary = await self._terms.glossary_for(text, scene)
        transformed = await self._transformer.run(
            post_id=post_id,
            mode=mode,
            text=text,
            classification=classification,
            glossary=glossary,
            source=source_settings.reliability.value,
            cap=cap_for(source_settings.reliability),
            language=scene,
        )
        reasons = review_reasons(
            source=source_settings,
            destination=destination_settings,
            classification=classification,
            transformed=transformed,
        )
        ai_sensitive: dict[str, Any] | None = None
        if not reasons and self._transformer.needs_sensitive_check(classification.language, text):
            # D-54: a post the keyword lists may not cover (not in Persian): the AI looks too
            found, ai_sensitive = await self._transformer.sensitive_check(
                post_id=post_id, text=text
            )
            reasons.extend(found)
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await repos.posts.get_for_update(post_id)
            if (
                post is None
                or post.content_version != version
                or post.processing_status != PostStatus.PROCESSING.value
            ):
                return "stale"  # edited meanwhile: the edit queued its own job
            # without AI text (no provider, failure) an approved post is published as a copy
            post.mode_used = (transformed.mode_used if transformed.text else Mode.COPY).value
            post.verification = transformed.verification.value if transformed.verification else None
            post.ai_output = transformed.ai_output
            if ai_sensitive is not None:  # D-54: what the AI's look found, for the record
                post.ai_output = {**(transformed.ai_output or {}), "sensitive_check": ai_sensitive}
                await repos.logs.add(
                    "sensitive_checked",
                    now,
                    post_id=post.id,
                    sensitive=ai_sensitive.get("sensitive"),
                    unchecked=ai_sensitive.get("unchecked"),
                )
            post.scores = transformed.scores
            post.processed_at = now
            post.updated_at = now
            # Phase 5 (D-42): the review level of the post's categories (only ever stricter)
            level, category = level_for(
                item_categories(post.classification, transformed.categories, cfg.review),
                cfg.review,
                await repos.settings.get(REVIEW_LEVELS_KEY, None),
            )
            reasons, semi = apply_level(reasons, level, category)
            post.auto_approve_at = None
            if reasons:
                post.processing_status = PostStatus.PENDING_REVIEW.value
                post.status_reason = ", ".join(reasons)
                review: dict[str, Any] = {
                    "reasons": reasons,
                    "version": version,
                    "mode_requested": mode.value,
                    "since": now.isoformat(),
                }
                if semi:  # published at this moment unless an admin decides first
                    post.auto_approve_at = auto_approve_moment(now, cfg.review)
                    review = semi_review(review, post.auto_approve_at)
                post.review = review
                await repos.logs.add(
                    "pending_review", now, post_id=post.id, reasons=reasons, semi=semi or None
                )
                return "pending_review"
            post.processing_status = PostStatus.APPROVED.value
            post.status_reason = None
            await enqueue_publish(repos, post.id, version, now, cfg.publish.max_attempts)
            await repos.logs.add("approved", now, post_id=post.id, mode=post.mode_used)
            return "approved"
