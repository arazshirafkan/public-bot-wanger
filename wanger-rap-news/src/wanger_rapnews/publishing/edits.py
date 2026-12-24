"""Edits of published posts (spec §5): ``UPDATE_DESTINATION`` edits the destination message(s)
in place (editMessageText / editMessageCaption); ``CREATE_CORRECTION`` adds a «⚠️ اصلاح خبر»
reply. A sensitive edit waits for a human first. When the destination cannot be edited (the
layout or the media changed, Telegram refused) the destination's ``edit_fallback`` decides:
``log`` (admins are told) or ``correction``."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.destinations import destination_of_chat
from wanger_rapnews.enums import EditBehavior, EditFallback, Mode, PostStatus, SendKind, SendStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.classify import Classifier
from wanger_rapnews.processing.transform import Transformer
from wanger_rapnews.publishing.compose import (
    admin_correction,
    article_plan_input,
    load_context,
    plan_input,
    published_chat,
)
from wanger_rapnews.publishing.planner import SendOp, build_plan
from wanger_rapnews.publishing.publisher import PublishService
from wanger_rapnews.publishing.render import Renderer
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import TelegramPost
from wanger_rapnews.storage.repositories import short_id
from wanger_rapnews.workers.errors import Deferred

log = logging.getLogger("wanger_rapnews.edits")

NOT_MODIFIED = ("message is not modified",)


def post_text(post: TelegramPost) -> str:
    """Everything a human reads in the post (album items' own captions included)."""
    parts = [post.text or post.caption or ""]
    parts += [str(m["caption"]) for m in post.media or [] if m.get("caption")]
    return "\n".join(p for p in parts if p)


def _media_ids(post: TelegramPost) -> list[str]:
    return sorted(str(m["file_unique_id"]) for m in post.media or [] if m.get("file_unique_id"))


class EditService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        renderer: Renderer,
        publisher: PublishService,
        classifier: Classifier,
        transformer: Transformer,
        notifier: Notifier,
        clock: Clock,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._renderer = renderer
        self._publisher = publisher
        self._classifier = classifier
        self._transformer = transformer
        self._notifier = notifier
        self._clock = clock

    async def apply(self, post_id: uuid.UUID, version: int, *, approved: bool = False) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            if post.content_version != version:
                return "stale"  # a newer edit has its own job
            if post.withdrawn_at is not None:  # Phase 5 (D-43): /correct … delete
                await repos.logs.add("edit_skipped", now, post_id=post_id, status="withdrawn")
                return "skip:withdrawn"
            corrected = admin_correction(post) is not None
            if corrected:  # Phase 5 (D-43): the admin's corrected text stays the news
                await repos.logs.add(
                    "edit_skipped", now, post_id=post_id, status="corrected_by_admin"
                )
        if corrected:
            sid = short_id(post_id)
            await self._notifier.send(
                f"✏️ منبع پست <code>{sid}</code> را ویرایش کرد، ولی متنِ اصلاح‌شدهٔ ادمین در کانال "
                f"می‌ماند. متن تازهٔ منبع: /post {sid} · برای تغییر: "
                f"<code>/correct {sid} edit &lt;متن&gt;</code>"
            )
            return "skip:corrected"
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None or post.content_version != version:
                return "stale"
            if post.processing_status == PostStatus.APPROVED.value:
                raise Deferred(30, "still publishing")
            if post.processing_status != PostStatus.PUBLISHED.value:
                await repos.logs.add(
                    "edit_skipped", now, post_id=post_id, status=post.processing_status
                )
                return f"skip:{post.processing_status}"
            # D-26: the channel the post is in (its language), not today's active channel
            ctx = await load_context(
                repos, post, self._cfg, chat_id=await published_chat(repos, post.id)
            )
            if ctx is None:
                return "no_destination"
            behavior = ctx.source_settings.edit_behavior
            language = ctx.language
            text = post_text(post)
            classification = self._classifier.classify(text)
            mode = Mode(post.mode_used or Mode.COPY.value)
            if not approved and classification.is_sensitive:
                post.pending_edit = {
                    "version": version,
                    "reasons": [f"sensitive:{t}" for t in classification.sensitive],
                    "created_at": now.isoformat(),
                }
                post.updated_at = now
                await repos.logs.add(
                    "edit_pending_review",
                    now,
                    post_id=post_id,
                    reasons=post.pending_edit["reasons"],
                )
                return "pending_review"
        if not approved and self._transformer.needs_sensitive_check(classification.language, text):
            # D-54: an edit the keyword lists may not cover (not in Persian): the AI looks too
            found, info = await self._transformer.sensitive_check(post_id=post_id, text=text)
            if found:
                async with self._db.tx() as repos:
                    post = await repos.posts.get_for_update(post_id)
                    if post is None or post.content_version != version:
                        return "stale"
                    post.pending_edit = {
                        "version": version,
                        "reasons": found,
                        "created_at": now.isoformat(),
                        "sensitive_check": info,
                    }
                    post.updated_at = now
                    await repos.logs.add("edit_pending_review", now, post_id=post_id, reasons=found)
                return "pending_review"
        if mode.uses_ai:
            result = await self._transformer.run(
                post_id=post_id,
                mode=mode,
                text=text,
                classification=classification,
                language=language,
            )
            async with self._db.tx() as repos:
                post = await repos.posts.get(post_id)
                if post is None or post.content_version != version:
                    return "stale"
                if result.review_reasons and not approved:
                    post.pending_edit = {
                        "version": version,
                        "reasons": result.review_reasons,
                        "created_at": now.isoformat(),
                    }
                    await repos.logs.add(
                        "edit_pending_review", now, post_id=post_id, reasons=result.review_reasons
                    )
                    return "pending_review"
                if result.text:
                    post.ai_output = result.ai_output
                    post.verification = result.verification.value if result.verification else None
                else:  # approved without AI text: the edit is published as a copy
                    post.mode_used = Mode.COPY.value
        if behavior is EditBehavior.CREATE_CORRECTION:
            outcome = await self._publisher.send_correction(post_id, version, "source edit")
            return f"correction:{outcome}"
        return await self._edit_in_place(post_id, version)

    # ---------------------------------------------------------------- Phase 3: the «📌» line
    async def edit_post_status(self, post_id: uuid.UUID, key: str) -> str:
        """A raised status line (D-33) edited in place under its own send keys (``key``: one
        per line value, so each line is edited once). Never a correction message: when the
        message cannot be edited, the line simply stays as it was (logged)."""
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            if post.withdrawn_at is not None:  # Phase 5: never edit a withdrawn news
                return "withdrawn"
            version = post.content_version
        return await self._edit_in_place(post_id, version, key=key)

    async def refresh_post(self, post_id: uuid.UUID, key: str) -> str:
        """Phase 5 (/correct <id> edit, D-43): the published messages get the post's current
        text — the admin's — under the correction's own send keys. No fallback here: the
        caller applies the channel's ``edit_fallback``."""
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            version = post.content_version
        return await self._edit_in_place(post_id, version, key=key, purpose="correction")

    async def edit_article_status(
        self, article_id: uuid.UUID, key: str, *, purpose: str = "status"
    ) -> str:
        """The same for a public-source item (one text message, D-18). Phase 5: ``purpose``
        "correction" — /correct <id> edit (its log names)."""
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None:
                return "missing"
            if article.withdrawn_at is not None and purpose == "status":
                return "withdrawn"  # Phase 5: never edit a withdrawn news
            rows = [
                r
                for r in await repos.published.for_article(article_id)
                if r.kind == SendKind.ARTICLE.value and r.status == SendStatus.SENT.value
            ]
            if not rows:
                return "not_sent"
            chat_id = rows[0].destination_chat_id
            target = await destination_of_chat(repos, self._cfg, chat_id)
            if target is None:
                return "no_destination"
            plan = build_plan(
                article_plan_input(
                    article,
                    destination=target.channel,
                    destination_settings=target.settings,
                    renderer=self._renderer,
                    cfg=self._cfg,
                    language=target.language,
                ),
                self._cfg.pipeline.publish,
            )
            rows.sort(key=lambda r: int((r.details or {}).get("index", 0)))
            if len(plan.ops) != len(rows) or any(
                op.method != r.method for op, r in zip(plan.ops, rows, strict=False)
            ):
                await repos.logs.add(
                    f"{purpose}_edit_skipped", self._clock.now(), level="warning",
                    article_id=article_id, reason="layout_changed",
                )  # fmt: skip
                return "layout_changed"
            pairs = [
                (op, r.id, list(r.destination_message_ids or []), r.text, r.details or {})
                for op, r in zip(plan.ops, rows, strict=False)
            ]
        changed = 0
        for index, (op, row_id, message_ids, shown, details) in enumerate(pairs):
            if op.text_kind is None or op.shown == shown or not message_ids:
                continue
            result = await self._publisher.send_op(
                f"{key}:{index}",
                self._edit_op(op, chat_id, message_ids, details),
                None,
                SendKind.EDIT,
                chat_id,
                None,
                None,
                {"edits": row_id, purpose: key},
                ok_errors=NOT_MODIFIED,
                article_id=article_id,
            )
            if result.status != "sent":
                async with self._db.tx() as repos:
                    await repos.logs.add(
                        f"{purpose}_edit_" + result.status, self._clock.now(), level="warning",
                        article_id=article_id, error=result.error,
                    )  # fmt: skip
                return result.status
            changed += 1
            async with self._db.tx() as repos:
                await repos.published.set_text(row_id, op.shown, self._clock.now())
        if changed:
            async with self._db.tx() as repos:
                await repos.logs.add(
                    f"{purpose}_edited", self._clock.now(), article_id=article_id,
                    messages=changed,
                )  # fmt: skip
        return f"edited:{changed}"

    async def _edit_in_place(
        self, post_id: uuid.UUID, version: int, *, key: str | None = None, purpose: str = "status"
    ) -> str:
        """``key`` (Phase 3): a status-line edit — its own send keys, no fallback message, and
        nothing logged when nothing changed. ``purpose`` (Phase 5): "correction" for an admin's
        /correct edit (its log names)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await repos.posts.get(post_id)
            if post is None:
                return "missing"
            rows = [
                r
                for r in await repos.published.for_post(post_id, SendKind.POST.value)
                if r.status == SendStatus.SENT.value
            ]
            # D-26: message ids belong to the chat they were sent to — edit them THERE, even
            # after another channel took over this language (a Phase 1 gap: the edit went to
            # whatever channel was active, with another chat's message ids)
            ctx = await load_context(
                repos, post, self._cfg, chat_id=rows[0].destination_chat_id if rows else None
            )
            if ctx is None:
                return "no_destination"
            fallback = ctx.destination_settings.edit_fallback
            parts = {str((r.details or {}).get("part")) for r in rows}
            text_only = "fallback" in parts
            published_media = (post.meta or {}).get("published_media")
            media_changed = (
                not text_only
                and published_media is not None
                and published_media != _media_ids(post)
            )
            plan = build_plan(
                plan_input(post, ctx, self._renderer, self._cfg, text_only=text_only),
                self._cfg.pipeline.publish,
            )
            rows.sort(key=lambda r: int((r.details or {}).get("index", 0)))
            ops = plan.ops
            same_layout = len(ops) == len(rows) and all(
                op.method == r.method for op, r in zip(ops, rows, strict=False)
            )
            chat_id = ctx.destination.chat_id
            pairs = [
                (op, r.id, list(r.destination_message_ids or []), r.text, r.details or {})
                for op, r in zip(ops, rows, strict=False)
            ]
        if key is not None and (media_changed or not same_layout):
            async with self._db.tx() as repos:
                await repos.logs.add(
                    f"{purpose}_edit_skipped", now, level="warning", post_id=post_id,
                    reason="media_changed" if media_changed else "layout_changed",
                )  # fmt: skip
            return "layout_changed"
        if media_changed:
            return await self._fallback(post_id, version, fallback, "media_changed")
        if not same_layout:
            return await self._fallback(post_id, version, fallback, "layout_changed")
        changed = 0
        uncertain = False
        for index, (op, row_id, message_ids, shown, details) in enumerate(pairs):
            if op.text_kind is None or op.shown == shown or not message_ids:
                continue
            edit = self._edit_op(op, chat_id, message_ids, details)
            result = await self._publisher.send_op(
                f"{key}:{index}" if key is not None else f"edit:{post_id}:v{version}:{index}",
                edit,
                None,
                SendKind.EDIT,
                chat_id,
                post_id,
                None,
                {"edits": row_id, "version": version, **({purpose: key} if key else {})},
                ok_errors=NOT_MODIFIED,
            )
            if result.status == "failed" and key is not None:
                async with self._db.tx() as repos:
                    await repos.logs.add(
                        f"{purpose}_edit_failed", now, level="warning", post_id=post_id,
                        error=result.error,
                    )  # fmt: skip
                return "failed"
            if result.status == "failed":
                return await self._fallback(post_id, version, fallback, result.error or "edit")
            uncertain = uncertain or result.status == "uncertain"
            changed += 1
            async with self._db.tx() as repos:  # what the destination shows now
                await repos.published.set_text(row_id, op.shown, self._clock.now())
        if key is not None and not changed and not uncertain:
            return "edited:0"
        async with self._db.tx() as repos:
            await repos.logs.add(
                (f"{purpose}_" if key is not None else "")
                + ("edit_uncertain" if uncertain else "edit_applied"),
                now,
                level="warning" if uncertain else "info",
                post_id=post_id,
                messages=changed,
                version=version,
            )
        return "uncertain" if uncertain else f"edited:{changed}"

    @staticmethod
    def _edit_op(
        op: SendOp, chat_id: int, message_ids: list[int], details: dict[str, Any]
    ) -> SendOp:
        if op.text_kind == "text":
            payload = {
                "chat_id": chat_id,
                "message_id": message_ids[0],
                "text": op.shown,
                "parse_mode": "HTML",
                "link_preview_options": op.payload.get("link_preview_options"),
            }
            return SendOp("editMessageText", payload, "edit", "text", op.shown)
        index = int(details.get("caption_index") or 0)
        message_id = message_ids[index] if index < len(message_ids) else message_ids[0]
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": op.shown,
            "parse_mode": "HTML",
        }
        caption_item = op.payload
        if op.method == "sendMediaGroup":
            items = op.payload.get("media") or []
            caption_item = items[index] if index < len(items) else {}
        if caption_item.get("show_caption_above_media"):
            payload["show_caption_above_media"] = True
        return SendOp("editMessageCaption", payload, "edit", "caption", op.shown)

    async def _fallback(
        self, post_id: uuid.UUID, version: int, fallback: EditFallback, reason: str
    ) -> str:
        async with self._db.tx() as repos:
            await repos.logs.add(
                "edit_not_applied",
                self._clock.now(),
                level="warning",
                post_id=post_id,
                reason=reason,
                fallback=fallback.value,
            )
        if fallback is EditFallback.CORRECTION:
            outcome = await self._publisher.send_correction(post_id, version, reason)
            return f"correction:{outcome}"
        await self._notifier.send(
            f"✏️ ویرایش پست <code>{short_id(post_id)}</code> در کانال مقصد اعمال نشد "
            f"({esc(reason)}). متن تازه ذخیره شد؛ جزئیات: /post {short_id(post_id)}"
        )
        return "fallback_logged"
