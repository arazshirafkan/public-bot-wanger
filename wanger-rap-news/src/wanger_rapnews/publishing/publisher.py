"""Publishing (core rule "never post twice"): every message is claim (unique idempotency key,
committed) → send → record. An unknown outcome (timeout, 5xx) is ``uncertain`` and never sent
again automatically; the admins are told. Rate limits are respected (pacing per chat, 429 →
the job waits ``retry_after``). If the media cannot be sent, the text still goes out alone.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import (
    TelegramNotSent,
    TelegramRateLimited,
    TelegramUncertain,
)
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.destinations import active_destinations, destination_for, destination_of_chat
from wanger_rapnews.enums import (
    ArticleStatus,
    CorrectionKind,
    CorrectionStatus,
    PostStatus,
    SendKind,
    SendStatus,
)
from wanger_rapnews.ports import BotApi, Clock, PublishGate, SendThrottle
from wanger_rapnews.publishing.compose import (
    article_plan_input,
    is_protected,
    load_context,
    plan_input,
)
from wanger_rapnews.publishing.fit import visible_text
from wanger_rapnews.publishing.planner import Plan, SendOp, build_plan
from wanger_rapnews.publishing.render import Attribution, Renderer
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Correction
from wanger_rapnews.storage.repositories import short_id
from wanger_rapnews.workers.errors import Deferred, RetryLater

log = logging.getLogger("wanger_rapnews.publish")

PAUSED_KEY = "publish.paused"
#: a send another process has claimed and not recorded yet is looked at again after this long
CLAIM_HELD_RETRY_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class SendResult:
    status: str  # sent | failed | uncertain
    message_ids: list[int] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Executed:
    status: str  # sent | failed | uncertain
    message_ids: list[int]
    media_failed: bool = False
    error: str | None = None

    @classmethod
    def of(
        cls, results: list[SendResult], *, media_failed: bool = False, error: str | None = None
    ) -> Executed:
        ids = [i for r in results for i in r.message_ids]
        if any(r.status == "uncertain" for r in results):
            status = "uncertain"
        elif results and all(r.status == "sent" for r in results):
            status = "sent"
        else:
            status = "failed"
        first_error = error or next((r.error for r in results if r.error), None)
        return cls(status, ids, media_failed, first_error)


def message_ids_of(result: Any) -> list[int]:
    if isinstance(result, dict) and "message_id" in result:
        return [int(result["message_id"])]
    if isinstance(result, list):
        return [int(r["message_id"]) for r in result if isinstance(r, dict) and "message_id" in r]
    return []


def _plain(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The same message without HTML (when Telegram rejects our markup — never lose the text)."""
    out = dict(payload)
    out.pop("parse_mode", None)
    for key in ("text", "caption"):
        if isinstance(out.get(key), str):
            out[key] = visible_text(out[key])
    if method == "sendMediaGroup":
        items = []
        for item in out.get("media", []):
            item = dict(item)
            item.pop("parse_mode", None)
            if isinstance(item.get("caption"), str):
                item["caption"] = visible_text(item["caption"])
            items.append(item)
        out["media"] = items
    return out


class PublishService:
    def __init__(
        self,
        db: Database,
        api: BotApi | None,
        cfg: AppConfig,
        renderer: Renderer,
        throttle: SendThrottle,
        notifier: Notifier,
        clock: Clock,
    ) -> None:
        self._db = db
        self._api = api
        self._cfg = cfg
        self._renderer = renderer
        self._throttle = throttle
        self._notifier = notifier
        self._clock = clock
        #: Phase 3 (D-33): the status service — set by runtime.py (it needs this service)
        self.gate: PublishGate | None = None

    @property
    def can_send(self) -> bool:
        """False without a bot token (``run-once --no-telegram``): then nothing may be claimed,
        or the claim would turn «uncertain» and its message would never go (D-59)."""
        return self._api is not None

    # ---------------------------------------------------------------- posts
    async def publish(self, post_id: uuid.UUID, version: int | None) -> str:
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            # no version check: an edit before publishing sends the post back to "received"
            # (so an older job skips it); an edit during publishing is applied afterwards
            if post.processing_status != PostStatus.APPROVED.value:
                return f"skip:{post.processing_status}"
            if await repos.settings.get(PAUSED_KEY, False):
                raise Deferred(self._cfg.pipeline.worker.idle_seconds, "paused")
            if self._api is None:
                raise Deferred(60, "no_bot_token")
            ctx = await load_context(repos, post, self._cfg)
            if ctx is None:
                raise Deferred(60, "no_destination")
            if self.gate is not None:  # Phase 3: a conflict waits for a human; a line rises
                held = await self.gate.before_publish(repos, "post", post)
                if held is not None:
                    return held
            shown_line = post.verification
            plan = build_plan(
                plan_input(post, ctx, self._renderer, self._cfg), self._cfg.pipeline.publish
            )
            if not plan.ops:
                post.processing_status = PostStatus.IGNORED_UNSUPPORTED.value
                post.status_reason = "nothing to publish (no text, media turned off)"
                post.updated_at = self._clock.now()
                await repos.logs.add("nothing_to_publish", self._clock.now(), post_id=post.id)
                return "nothing"
            chat_id = ctx.destination.chat_id
            mode_used = post.mode_used
            version = post.content_version
            await repos.logs.add(
                "publish_started",
                self._clock.now(),
                post_id=post.id,
                layout=plan.layout,
                caption_layout=plan.caption_layout,
                messages=len(plan.ops),
                destination=chat_id,
                media_withheld="protected_content" if is_protected(post) else None,
            )
        done = await self._execute(
            plan,
            key=f"post:{post_id}",
            kind=SendKind.POST,
            chat_id=chat_id,
            post_id=post_id,
            mode_used=mode_used,
            version=version,
        )
        outcome = await self._finish(post_id, done)
        if outcome == "published" and self.gate is not None:
            await self._after_publish("post", post_id, shown_line)
        return outcome

    async def _after_publish(self, kind: str, item_id: uuid.UUID, shown: str | None) -> None:
        """Never fails the publish job: the post is out, a retry would only skip it."""
        assert self.gate is not None
        try:
            await self.gate.after_publish(kind, item_id, shown)
        except Exception:
            log.exception("after_publish_failed", extra={"item": short_id(item_id)})

    async def _finish(self, post_id: uuid.UUID, done: Executed) -> str:
        now = self._clock.now()
        if done.status == "failed":
            async with self._db.tx() as repos:  # logged in its own transaction, then retried
                await repos.logs.add(
                    "publish_failed", now, level="warning", post_id=post_id, error=done.error
                )
            raise RetryLater(done.error or "send failed")
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            meta = dict(post.meta or {})
            if done.media_failed:
                meta["media_failed"] = done.error
            meta["published_media"] = sorted(
                str(m.get("file_unique_id")) for m in post.media or [] if m.get("file_unique_id")
            )
            post.meta = meta
            post.updated_at = now
            if done.status == "uncertain":
                post.processing_status = PostStatus.UNCERTAIN.value
                post.status_reason = "the send outcome is unknown: check the channel"
                await repos.logs.add("publish_uncertain", now, level="error", post_id=post_id)
            else:
                post.processing_status = PostStatus.PUBLISHED.value
                post.published_at = now
                await repos.logs.add(
                    "published",
                    now,
                    post_id=post_id,
                    message_ids=done.message_ids,
                    media_failed=done.media_failed or None,
                )
        if done.status == "uncertain":
            await self._notifier.send(
                f"⚠️ معلوم نیست پست <code>{short_id(post_id)}</code> منتشر شد یا نه "
                "(پاسخ تلگرام نرسید). دوباره فرستاده نمی‌شود؛ لطفاً کانال مقصد را ببینید."
            )
            return "uncertain"
        if done.media_failed:
            await self._notifier.send(
                f"⚠️ رسانهٔ پست <code>{short_id(post_id)}</code> فرستاده نشد و فقط متن منتشر "
                f"شد. خطا: {esc(done.error or '-')}"
            )
        return "published"

    # ---------------------------------------------------------------- Phase 2: articles
    async def publish_article(self, article_id: uuid.UUID) -> str:
        """A public-source item: one text message (headline, summary, excerpt, status, the
        attribution with the article's link). The same claim → send → record as a post: the
        key ``article:<id>`` is sent once, whatever happens (golden rule 6)."""
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None:
                return "missing"
            if article.status != ArticleStatus.APPROVED.value:
                return f"skip:{article.status}"
            if await repos.settings.get(PAUSED_KEY, False):
                raise Deferred(self._cfg.pipeline.worker.idle_seconds, "paused")
            if self._api is None:
                raise Deferred(60, "no_bot_token")
            # D-26: only the channel of the article's language (its text is in that language)
            target = await destination_for(repos, self._cfg, article.scene)
            if target is None:
                raise Deferred(60, "no_destination")
            if self.gate is not None:  # Phase 3: a conflict waits for a human; a line rises
                held = await self.gate.before_publish(repos, "article", article)
                if held is not None:
                    return held
            shown_line = article.verification
            destination = target.channel
            plan = build_plan(
                article_plan_input(
                    article,
                    destination=destination,
                    destination_settings=target.settings,
                    renderer=self._renderer,
                    cfg=self._cfg,
                    language=target.language,
                ),
                self._cfg.pipeline.publish,
            )
            chat_id = destination.chat_id
            mode_used = article.mode_used
            await repos.logs.add(
                "publish_started", self._clock.now(), article_id=article.id,
                layout=plan.layout, messages=len(plan.ops), destination=chat_id,
            )  # fmt: skip
        done = await self._execute(
            plan,
            key=f"article:{article_id}",
            kind=SendKind.ARTICLE,
            chat_id=chat_id,
            post_id=None,
            mode_used=mode_used,
            version=None,
            article_id=article_id,
        )
        outcome = await self._finish_article(article_id, done)
        if outcome == "published" and self.gate is not None:
            await self._after_publish("article", article_id, shown_line)
        return outcome

    async def _finish_article(self, article_id: uuid.UUID, done: Executed) -> str:
        now = self._clock.now()
        if done.status == "failed":
            async with self._db.tx() as repos:
                await repos.logs.add(
                    "publish_failed", now, level="warning", article_id=article_id,
                    error=done.error,
                )  # fmt: skip
            raise RetryLater(done.error or "send failed")
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None:
                return "missing"
            article.updated_at = now
            if done.status == "uncertain":
                article.status = ArticleStatus.UNCERTAIN.value
                article.status_reason = "the send outcome is unknown: check the channel"
                await repos.logs.add("publish_uncertain", now, level="error", article_id=article_id)
            else:
                article.status = ArticleStatus.PUBLISHED.value
                article.published_at = now
                await repos.logs.add(
                    "published", now, article_id=article_id, message_ids=done.message_ids
                )
        if done.status == "uncertain":
            await self._notifier.send(
                f"⚠️ معلوم نیست خبر <code>{short_id(article_id)}</code> منتشر شد یا نه "
                "(پاسخ تلگرام نرسید). دوباره فرستاده نمی‌شود؛ لطفاً کانال مقصد را ببینید."
            )
            return "uncertain"
        return "published"

    # ---------------------------------------------------------------- tests, corrections
    async def send_tests(
        self, request_key: str, language: str | None = None
    ) -> list[tuple[str, str]]:
        """Phase 2 (D-26): a test message to every active channel (or to the one of
        ``language``), each in its own language: [(channel label, outcome)] — empty when there
        is no such channel."""
        async with self._db.tx() as repos:
            targets = await active_destinations(repos, self._cfg)
        if language is not None:
            targets = [t for t in targets if t.language == language]
        out = []
        for target in targets:
            key = request_key if len(targets) == 1 else f"{request_key}:{target.language}"
            out.append((target.label, await self.send_test(key, target.language)))
        return out

    async def send_test(self, request_key: str, language: str | None = None) -> str:
        async with self._db.tx() as repos:
            if await repos.settings.get(PAUSED_KEY, False):
                return "paused"
            if self._api is None:
                return "no_bot_token"
            target = await destination_for(repos, self._cfg, language)
            if target is None:
                return "no_destination"
            destination = target.channel
            cta = target.settings.cta_text
        pack = self._cfg.languages.pack(target.language)
        body = self._renderer.body(body_html=esc(pack.test_message), language=target.language)
        footer = self._renderer.footer(
            Attribution(
                source_username=None,
                source_title=pack.test_source,
                source_url=None,
                cta_text=cta,
                destination_username=destination.username,
            ),
            language=target.language,
        )
        op = SendOp(
            method="sendMessage",
            payload={
                "chat_id": destination.chat_id,
                "text": f"{body}\n\n{footer}",
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
            part="text",
            text_kind="text",
            shown=f"{body}\n\n{footer}",
        )
        try:
            done = await self._execute(
                Plan("text", [op]),
                key=f"test:{request_key}",
                kind=SendKind.TEST,
                chat_id=destination.chat_id,
                post_id=None,
                mode_used=None,
                version=None,
            )
        except Deferred:  # a 429 or a claim held elsewhere: the admin simply tries again
            return "busy"
        return done.status

    async def send_correction(
        self,
        post_id: uuid.UUID,
        version: int,
        reason: str,
        *,
        key: str | None = None,
        record: bool = True,
    ) -> str:
        """A «⚠️ اصلاح خبر» reply with the current text (spec §5, edits). Phase 5 (D-43):
        ``key`` — an admin's /correct has its own send key (one correction message per
        correction); ``record`` — the ``corrections`` row (the admin's own row is written by
        CorrectionService)."""
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None or self._api is None:
                return "missing"
            sent = [
                r
                for r in await repos.published.for_post(post_id, SendKind.POST.value)
                if r.status == SendStatus.SENT.value and r.destination_message_ids
            ]
            # D-26: the correction replies in the channel the post is in
            ctx = await load_context(
                repos, post, self._cfg, chat_id=sent[0].destination_chat_id if sent else None
            )
            if ctx is None:
                return "no_destination"
            plan = build_plan(
                plan_input(post, ctx, self._renderer, self._cfg, correction=True, text_only=True),
                self._cfg.pipeline.publish,
            )
            reply_to = sent[0].destination_message_ids[0] if sent else None
            chat_id = ctx.destination.chat_id
            await repos.logs.add(
                "correction_started", self._clock.now(), post_id=post_id, reason=reason
            )
        ops = list(plan.ops)
        if ops and reply_to is not None:
            first = ops[0]
            payload = {
                **first.payload,
                "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True},
            }
            ops[0] = SendOp(first.method, payload, first.part, first.text_kind, first.shown)
        done = await self._execute(
            Plan("text", ops),
            key=key or f"correction:{post_id}:v{version}",
            kind=SendKind.CORRECTION,
            chat_id=chat_id,
            post_id=post_id,
            mode_used=None,
            version=version,
        )
        async with self._db.tx() as repos:
            now = self._clock.now()
            await repos.logs.add(f"correction_{done.status}", now, post_id=post_id)
            if record:  # Phase 5: spec §6 corrections
                await repos.corrections.add(
                    Correction(
                        telegram_post_id=post_id,
                        kind=(
                            CorrectionKind.SOURCE_EDIT
                            if reason == "source edit"
                            else CorrectionKind.EDIT_FALLBACK
                        ).value,
                        status=(
                            CorrectionStatus.DONE
                            if done.status == "sent"
                            else CorrectionStatus.FAILED
                        ).value,
                        text=reason,
                        destination_chat_id=chat_id,
                        result={"status": done.status, "messages": done.message_ids},
                        error=done.error,
                        created_at=now,
                        updated_at=now,
                    )
                )
        return done.status

    # ---------------------------------------------------------------- Phase 5: /correct (D-43)
    async def send_article_correction(self, article_id: uuid.UUID, key: str) -> Executed:
        """A «⚠️ اصلاح خبر» reply with an article's current text, in its channel."""
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None or self._api is None:
                return Executed("failed", [], error="missing")
            sent = [
                r
                for r in await repos.published.for_article(article_id)
                if r.kind == SendKind.ARTICLE.value
                and r.status == SendStatus.SENT.value
                and r.destination_message_ids
            ]
            if not sent:
                return Executed("failed", [], error="not_sent")
            target = await destination_of_chat(repos, self._cfg, sent[0].destination_chat_id)
            if target is None:
                return Executed("failed", [], error="no_destination")
            plan = build_plan(
                article_plan_input(
                    article,
                    destination=target.channel,
                    destination_settings=target.settings,
                    renderer=self._renderer,
                    cfg=self._cfg,
                    correction=True,
                    language=target.language,
                ),
                self._cfg.pipeline.publish,
            )
            reply_to = sent[0].destination_message_ids[0]
        ops = list(plan.ops)
        if ops:
            first = ops[0]
            payload = {
                **first.payload,
                "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True},
            }
            ops[0] = SendOp(first.method, payload, first.part, first.text_kind, first.shown)
        return await self._execute(
            Plan("text", ops),
            key=key,
            kind=SendKind.CORRECTION,
            chat_id=target.channel.chat_id,
            post_id=None,
            mode_used=None,
            version=None,
            article_id=article_id,
        )

    async def send_note(
        self,
        *,
        key: str,
        chat_id: int,
        reply_to: int | None,
        text_html: str,
        post_id: uuid.UUID | None = None,
        article_id: uuid.UUID | None = None,
    ) -> Executed:
        """One «⚠️ اصلاح خبر» text message under the original (an admin's note, a withdrawal):
        claim → send → record under ``key``, like every send."""
        if self._api is None:
            return Executed("failed", [], error="no_bot_token")
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        op = SendOp("sendMessage", payload, "text", "text", text_html)
        return await self._execute(
            Plan("text", [op]),
            key=key,
            kind=SendKind.CORRECTION,
            chat_id=chat_id,
            post_id=post_id,
            mode_used=None,
            version=None,
            article_id=article_id,
        )

    # ---------------------------------------------------------------- Phase 6 (D-47)
    async def send_plan(
        self,
        plan: Plan,
        *,
        key: str,
        kind: SendKind,
        chat_id: int,
        post_id: uuid.UUID | None,
        mode_used: str | None,
        version: int | None,
        article_id: uuid.UUID | None = None,
    ) -> Executed:
        """A plan for another chat (a routed channel's copy): the same claim → send → record
        of every message, under ``key:<index>``."""
        if self._api is None:
            return Executed("failed", [], error="no_bot_token")
        return await self._execute(
            plan,
            key=key,
            kind=kind,
            chat_id=chat_id,
            post_id=post_id,
            mode_used=mode_used,
            version=version,
            article_id=article_id,
        )

    # ---------------------------------------------------------------- execution
    async def _execute(
        self,
        plan: Plan,
        *,
        key: str,
        kind: SendKind,
        chat_id: int,
        post_id: uuid.UUID | None,
        mode_used: str | None,
        version: int | None,
        article_id: uuid.UUID | None = None,
    ) -> Executed:
        results: list[SendResult] = []
        first_id: int | None = None
        for index, op in enumerate(plan.ops):
            details = {
                "part": op.part,
                "text_kind": op.text_kind,
                "layout": plan.layout,
                "index": index,
                "caption_index": op.caption_index,
                "version": version,
            }
            result = await self.send_op(
                f"{key}:{index}", op, first_id, kind, chat_id, post_id, mode_used, details,
                article_id=article_id,
            )  # fmt: skip
            if index == 0 and result.status == "failed" and plan.fallback:
                # the media cannot be sent: publish the text alone (never lose the text)
                fallback: list[SendResult] = []
                for j, fop in enumerate(plan.fallback):
                    fdetails = {
                        **details,
                        "part": "fallback",
                        "index": j,
                        "text_kind": "text",
                        "layout": "text",
                    }
                    sent = await self.send_op(
                        f"{key}:f{j}", fop, None, kind, chat_id, post_id, mode_used, fdetails,
                        article_id=article_id,
                    )  # fmt: skip
                    fallback.append(sent)
                    if fallback[-1].status == "failed":
                        break
                return Executed.of(fallback, media_failed=True, error=result.error)
            results.append(result)
            if index == 0 and result.message_ids:
                first_id = result.message_ids[0]
            if result.status == "failed":
                break  # the rest is sent when the job is retried
        return Executed.of(results)

    async def send_op(
        self,
        key: str,
        op: SendOp,
        first_id: int | None,
        kind: SendKind,
        chat_id: int,
        post_id: uuid.UUID | None,
        mode_used: str | None,
        details: dict[str, Any],
        *,
        ok_errors: tuple[str, ...] = (),
        article_id: uuid.UUID | None = None,
    ) -> SendResult:
        """Claim → send → record one message. ``ok_errors``: answers that mean "already
        done" (an edit to the same text: "message is not modified")."""
        payload = dict(op.payload)
        if op.reply_to_first and first_id is not None:
            payload["reply_parameters"] = {
                "message_id": first_id,
                "allow_sending_without_reply": True,
            }
        async with self._db.tx() as repos:
            row = await repos.published.claim(
                key=key,
                post_id=post_id,
                kind=kind.value,
                chat_id=chat_id,
                method=op.method,
                now=self._clock.now(),
                max_attempts=self._cfg.pipeline.publish.max_attempts,
                mode_used=mode_used,
                details=details,
                article_id=article_id,
            )
            if row is None:  # sent before, uncertain, held by another run, or out of attempts
                existing = await repos.published.get(key)
                if existing is None:
                    return SendResult("failed", error="claim lost")
                if existing.status == SendStatus.CLAIMED.value:
                    # another process is sending it right now: look again later (a claim that
                    # never finishes becomes "uncertain" through the scheduler, never re-sent)
                    raise Deferred(CLAIM_HELD_RETRY_SECONDS, "claim_held")
                return SendResult(
                    existing.status,
                    list(existing.destination_message_ids or []),
                    existing.error,
                )
        assert self._api is not None
        await self._throttle.wait(chat_id, self._cfg.pipeline.publish.min_interval_seconds)
        try:
            result = await self._call(op.method, payload)
        except TelegramRateLimited as exc:
            await self._record(key, SendStatus.FAILED, error=str(exc), refund=True)
            raise Deferred(exc.retry_after + 1, "rate_limited") from None
        except TelegramNotSent as exc:
            if any(marker in (exc.description or "").lower() for marker in ok_errors):
                await self._record(key, SendStatus.SENT, message_ids=[], text=op.shown)
                return SendResult("sent")
            await self._record(key, SendStatus.FAILED, error=exc.description)
            return SendResult("failed", error=exc.description)
        except TelegramUncertain as exc:
            await self._record(key, SendStatus.UNCERTAIN, error=exc.description)
            return SendResult("uncertain", error=exc.description)
        ids = message_ids_of(result)
        await self._record(key, SendStatus.SENT, message_ids=ids, text=op.shown, chat_id=chat_id)
        return SendResult("sent", ids)

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        assert self._api is not None
        try:
            return await self._api.call(method, payload)
        except TelegramNotSent as exc:
            if "parse" in (exc.description or "").lower() and (
                payload.get("parse_mode") or method == "sendMediaGroup"
            ):
                log.warning("html_rejected_sending_plain", extra={"method": method})
                return await self._api.call(method, _plain(method, payload))
            raise

    async def _record(
        self,
        key: str,
        status: SendStatus,
        *,
        message_ids: list[int] | None = None,
        error: str | None = None,
        text: str | None = None,
        refund: bool = False,
        chat_id: int | None = None,
    ) -> None:
        async with self._db.tx() as repos:
            row = await repos.published.get(key)
            if row is None:
                return
            await repos.published.finish(
                row,
                status,
                self._clock.now(),
                message_ids=message_ids,
                error=error,
                text=text,
                refund_attempt=refund,
            )
            if status is SendStatus.SENT and chat_id is not None and message_ids:
                await repos.bot_messages.add(chat_id, message_ids, row.id, self._clock.now())
