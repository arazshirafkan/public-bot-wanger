"""Human review (spec §5, §8): cards with ✅ / ❌ to the admins, /pending, /approve, /reject.

A card shows exactly what would be published. Approving a post whose AI step failed or had no
provider publishes it as a COPY (its mode_used is already ``copy``). An admin may also publish
a post the bot thought a duplicate. A pending EDIT (a sensitive edit of a published post) is
approved / rejected the same way.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import truncate
from wanger_rapnews.enums import JobKind, Mode, PostStatus
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.processing.pipeline import enqueue_publish
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

log = logging.getLogger("wanger_rapnews.review")


def review_keyboard(post_id: uuid.UUID, *, edit: bool = False) -> dict[str, Any]:
    prefix = "ed" if edit else "rv"
    return {
        "inline_keyboard": [
            [
                {"text": "✅ تأیید", "callback_data": f"{prefix}:a:{post_id.hex}"},
                {"text": "❌ رد", "callback_data": f"{prefix}:r:{post_id.hex}"},
            ]
        ]
    }


class ReviewService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        notifier: Notifier,
        clock: Clock,
        wake: WakeBus,
        sensitive_labels: dict[str, str],
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._notifier = notifier
        self._clock = clock
        self._wake = wake
        self._labels = sensitive_labels

    @property
    def pending_limit(self) -> int:
        """How many items ``/pending`` lists (per table: posts, Phase 2's articles)."""
        return self._cfg.pipeline.review.pending_list_limit

    # ---------------------------------------------------------------- lookup
    async def find(self, repos: Repos, raw: str) -> TelegramPost | str:
        """A post by full id or its first ≥ 6 hex digits; otherwise a Persian error."""
        value = raw.strip().lower().replace("-", "")
        if not (6 <= len(value) <= 32) or any(c not in "0123456789abcdef" for c in value):
            return "شناسهٔ پست معتبر نیست (۶ تا ۳۲ نویسهٔ هگز، مثل 1a2b3c4d)."
        if len(value) == 32:
            post = await repos.posts.get(uuid.UUID(value))
            return post or "پستی با این شناسه پیدا نشد."
        found = await repos.posts.by_short_id(value)
        if not found:
            return "پستی با این شناسه پیدا نشد."
        if len(found) > 1:
            return "چند پست با این شروع هست؛ شناسهٔ بلندتری بفرستید."
        return found[0]

    # ---------------------------------------------------------------- decisions
    async def approve(self, raw: str, admin_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await self.find(repos, raw)
            if isinstance(post, str):
                return post
            sid = short_id(post.id)
            if post.pending_edit:
                edit = dict(post.pending_edit)
                post.pending_edit = None
                await repos.jobs.enqueue(
                    key=f"edit:{post.id}:v{edit['version']}:approved",
                    kind=JobKind.EDIT.value,
                    post_id=post.id,
                    now=now,
                    max_attempts=self._cfg.pipeline.publish.max_attempts,
                    details={"version": edit["version"], "approved": True, "by": admin_id},
                )
                await repos.logs.add("edit_approved", now, post_id=post.id, by=admin_id)
                reply = f"✅ ویرایش پست <code>{sid}</code> تأیید شد و اعمال می‌شود."
            elif post.processing_status in (
                PostStatus.PENDING_REVIEW.value,
                PostStatus.IGNORED_DUPLICATE.value,
            ):
                forced = post.processing_status == PostStatus.IGNORED_DUPLICATE.value
                post.processing_status = PostStatus.APPROVED.value
                post.status_reason = None
                if not post.mode_used:
                    post.mode_used = Mode.COPY.value
                review = dict(post.review or {})
                review.update({"decision": "approved", "by": admin_id, "at": now.isoformat()})
                post.review = review
                post.updated_at = now
                await enqueue_publish(
                    repos,
                    post.id,
                    post.content_version,
                    now,
                    self._cfg.pipeline.publish.max_attempts,
                )
                await repos.logs.add(
                    "approved_by_admin", now, post_id=post.id, by=admin_id,
                    forced_duplicate=forced or None,
                )  # fmt: skip
                reply = f"✅ پست <code>{sid}</code> تأیید شد و در صف انتشار است."
            else:
                status = texts.STATUS_FA.get(post.processing_status, post.processing_status)
                return f"پست <code>{sid}</code> منتظر تأیید نیست (وضعیت: {status})."
        await self._wake.notify(WORK_TOPIC)
        return reply

    async def reject(self, raw: str, admin_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await self.find(repos, raw)
            if isinstance(post, str):
                return post
            sid = short_id(post.id)
            if post.pending_edit:
                post.pending_edit = None
                await repos.logs.add("edit_rejected", now, post_id=post.id, by=admin_id)
                return f"❌ ویرایش پست <code>{sid}</code> رد شد؛ کانال مقصد تغییری نمی‌کند."
            if post.processing_status != PostStatus.PENDING_REVIEW.value:
                status = texts.STATUS_FA.get(post.processing_status, post.processing_status)
                return f"پست <code>{sid}</code> منتظر تأیید نیست (وضعیت: {status})."
            post.processing_status = PostStatus.REJECTED.value
            review = dict(post.review or {})
            review.update({"decision": "rejected", "by": admin_id, "at": now.isoformat()})
            post.review = review
            post.status_reason = "rejected by an admin"
            post.updated_at = now
            await repos.jobs.cancel_for_post(post.id, JobKind.PUBLISH.value, now)
            await repos.logs.add("rejected_by_admin", now, post_id=post.id, by=admin_id)
            return f"❌ پست <code>{sid}</code> رد شد."

    async def retry(self, raw: str, admin_id: int) -> str:
        """A FAILED post back to the publish queue (never an uncertain one: it may be out)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            post = await self.find(repos, raw)
            if isinstance(post, str):
                return post
            sid = short_id(post.id)
            if post.processing_status != PostStatus.FAILED.value:
                status = texts.STATUS_FA.get(post.processing_status, post.processing_status)
                return f"فقط پست ناموفق دوباره فرستاده می‌شود (وضعیت <code>{sid}</code>: {status})."
            post.processing_status = PostStatus.APPROVED.value
            post.updated_at = now
            reset = await repos.published.reset_failed(post.id, now)
            await enqueue_publish(
                repos, post.id, post.content_version, now, self._cfg.pipeline.publish.max_attempts
            )
            await repos.logs.add("retry_by_admin", now, post_id=post.id, by=admin_id, sends=reset)
        await self._wake.notify(WORK_TOPIC)
        return f"🔁 پست <code>{sid}</code> دوباره در صف انتشار است."

    # ---------------------------------------------------------------- cards
    def card(self, post: TelegramPost) -> str:
        sid = short_id(post.id)
        edit = bool(post.pending_edit)
        title = "✏️ ویرایش حساس یک پست منتشرشده" if edit else "🕵️ پست منتظر تأیید"
        source = f"@{post.chat_username}" if post.chat_username else str(post.chat_id)
        link = (
            f' · <a href="{esc(post.source_message_url)}">پست اصلی</a>'
            if post.source_message_url
            else ""
        )
        reasons = (
            (post.pending_edit or {}).get("reasons") if edit else (post.review or {}).get("reasons")
        )
        reason_text = " · ".join(texts.reason_fa(r, self._labels) for r in reasons or [])
        mode = texts.MODE_FA.get(post.mode_used or "copy", post.mode_used or "copy")
        preview_len = self._cfg.pipeline.review.preview_chars
        if post.mode_used and Mode(post.mode_used).uses_ai and post.ai_output:
            body = f"{post.ai_output.get('headline', '')}\n\n{post.ai_output.get('text', '')}"
        else:
            body = post_text(post) or "(بدون متن — فقط رسانه)"
        media = len(post.media or [])
        lines = [
            f"<b>{title}</b> — <code>{sid}</code>",
            f"منبع: {esc(source)}{link}",
            f"حالت انتشار: {esc(mode)}" + (f" · رسانه: {media}" if media else ""),
            f"دلیل: {esc(reason_text or '-')}",
        ]
        semi = (
            None if edit else texts.semi_line(post.review, self._cfg.languages.pack(None).timezone)
        )
        if semi:  # Phase 5 (D-42)
            lines.append(semi)
        lines += [
            "",
            esc(truncate(body.strip(), preview_len)),
            "",
            f"/approve {sid} · /reject {sid}",
        ]
        return "\n".join(lines)

    async def send_cards(self) -> int:
        if not self._cfg.pipeline.review.notify_admins:
            return 0
        async with self._db.tx() as repos:
            posts = await repos.posts.needing_cards(self._cfg.pipeline.review.max_cards_per_cycle)
            work = [(p.id, self.card(p), bool(p.pending_edit)) for p in posts]
        sent_total = 0
        for post_id, text, edit in work:
            sent = await self._notifier.send(
                text, everyone=True, keyboard=review_keyboard(post_id, edit=edit)
            )
            sent_total += len(sent)
            async with self._db.tx() as repos:
                post = await repos.posts.get(post_id)
                if post is None:
                    continue
                cards = [list(pair) for pair in sent]
                if edit and post.pending_edit:
                    pending = dict(post.pending_edit)
                    pending["cards_version"] = pending.get("version")
                    pending["cards"] = cards
                    post.pending_edit = pending
                elif post.processing_status == PostStatus.PENDING_REVIEW.value:
                    review = dict(post.review or {})
                    review["cards_version"] = post.content_version
                    review["cards"] = cards
                    post.review = review
                await repos.logs.add(
                    "review_card_sent", self._clock.now(), post_id=post_id, admins=len(sent)
                )
        return sent_total

    # ---------------------------------------------------------------- Phase 5: semi-automatic
    async def approve_due(self) -> int:
        """A semi-automatic post nobody rejected goes out at its moment (D-42): the same path
        as an admin's ✅, by ``auto``. A decision, a pending edit or a new version (the source
        edited it: the pipeline decides again) leaves it alone."""
        cfg = self._cfg.pipeline
        now = self._clock.now()
        async with self._db.tx() as repos:
            due = await repos.posts.due_auto_approve(now, cfg.review.semi_per_cycle)
        approved: list[str] = []
        for post_id in due:
            async with self._db.tx() as repos:
                post = await repos.posts.get_for_update(post_id)
                if (
                    post is None
                    or post.processing_status != PostStatus.PENDING_REVIEW.value
                    or post.auto_approve_at is None
                    or post.auto_approve_at > now
                ):
                    continue
                review = dict(post.review or {})
                post.auto_approve_at = None
                if (
                    review.get("decision")
                    or review.get("level") != "semi"
                    or review.get("version", post.content_version) != post.content_version
                    or post.pending_edit
                ):
                    continue
                post.processing_status = PostStatus.APPROVED.value
                post.status_reason = None
                if not post.mode_used:
                    post.mode_used = Mode.COPY.value
                review.update({"decision": "approved", "by": "auto", "at": now.isoformat()})
                post.review = review
                post.updated_at = now
                await enqueue_publish(
                    repos, post.id, post.content_version, now, cfg.publish.max_attempts
                )
                await repos.logs.add("approved_semi_auto", now, post_id=post.id)
                approved.append(short_id(post.id))
        if approved:
            await self._wake.notify(WORK_TOPIC)
            ids = " ".join(f"<code>{sid}</code>" for sid in approved)
            await self._notifier.send(
                f"⏳ نیمه‌خودکار: مهلت بازبینی تمام شد و کسی رد نکرد؛ منتشر می‌شود: {ids}\n"
                "اگر لازم شد: /correct &lt;id&gt; delete"
            )
        return len(approved)

    async def pending_text(self) -> str:
        limit = self._cfg.pipeline.review.pending_list_limit
        async with self._db.tx() as repos:
            posts = await repos.posts.by_status(PostStatus.PENDING_REVIEW, limit)
            total = await repos.posts.count_status(PostStatus.PENDING_REVIEW)
            edits = [p for p in await repos.posts.needing_cards(limit) if p.pending_edit]
            if not posts and not edits:
                return "✅ هیچ پستی منتظر تأیید نیست."
            lines = [f"<b>🕵️ منتظر تأیید: {total}</b>"]
            for post in posts:
                reasons = (post.review or {}).get("reasons") or []
                reason = texts.reason_fa(reasons[0], self._labels) if reasons else "-"
                preview = truncate(" ".join(post_text(post).split()), 80) or "(رسانه)"
                lines.append(
                    f"• <code>{short_id(post.id)}</code> {esc(preview)}\n  ↳ {esc(reason)}"
                )
            for post in edits:
                lines.append(f"• ✏️ ویرایش <code>{short_id(post.id)}</code>")
            lines.append("\nتأیید: /approve &lt;id&gt; · رد: /reject &lt;id&gt;")
            return "\n".join(lines)
