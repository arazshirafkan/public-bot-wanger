"""The owner's review: cards in private chat with ✅ تأیید · 📤 انتشار فوری · ✏️ ویرایش · ❌ رد.

- Taps, edits and commands are read in the next run (getUpdates).
- A tap counts only for the version that was shown (``version_of``): when the text or the deadline
  changed since, the old card is closed and a new one is sent.
- Edit: the bot asks for the text as a reply; it becomes a human text, is compared with the source,
  and comes back as a new card. It still needs an approval.
- Waiting items expire: too old, or the deadline has passed. An approval cannot revive them.
- Only WANGER_STUDY_OWNER_ID and WANGER_STUDY_ADMIN_IDS may decide.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from wanger_study.config.models import AppConfig
from wanger_study.core.telegram.client import TelegramError
from wanger_study.core.telegram.types import CallbackQuery, Message
from wanger_study.core.telegram_html import esc
from wanger_study.core.text import to_persian_digits
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, ReviewRequest, Summary
from wanger_study.domain.draft import CONDITION_LABEL, FUNDING_LABEL, Draft
from wanger_study.domain.editorial import HUMAN_EDIT, join_reasons, reasons_fa
from wanger_study.domain.enums import (
    ArticleStatus,
    JobStatus,
    ReviewAction,
    Stage,
    SummaryOrigin,
)
from wanger_study.domain.guard import GuardReport, StudyGuard, describe
from wanger_study.domain.opportunities import Relation
from wanger_study.formatting.review_card import ReviewCard, render_review_card
from wanger_study.services.context import RunContext
from wanger_study.services.opportunities import (
    OpportunityService,
    closed_as,
    is_correction,
    over,
)
from wanger_study.services.posts import PostBuilder, source_text, version_of

log = logging.getLogger("wanger_study.review")

CALLBACK_PREFIX = "rv"
ACTION_CODES = {
    "a": ReviewAction.APPROVE,
    "p": ReviewAction.PUBLISH,
    "e": ReviewAction.EDIT,
    "r": ReviewAction.REJECT,
}
CODES = {action: code for code, action in ACTION_CODES.items()}
BUTTONS_FA = (
    ((ReviewAction.APPROVE, "✅ تأیید"), (ReviewAction.PUBLISH, "📤 انتشار فوری")),
    ((ReviewAction.EDIT, "✏️ ویرایش"), (ReviewAction.REJECT, "❌ رد")),
)
PUBLISH_NOW_PRIORITY = 1000
OUTCOME_FA: dict[str, str] = {
    ReviewAction.APPROVE.value: "✅ تأیید شد؛ در صف انتشار",
    ReviewAction.PUBLISH.value: "📤 تأیید شد؛ اول صف انتشار",
    ReviewAction.REJECT.value: "❌ رد شد",
    "edited": "✏️ ویرایش شد؛ کارت تازه می‌آید",
    "expired": "⌛ منقضی شد",
    "changed": "🔄 خبر عوض شد؛ کارت تازه می‌آید",
    "closed": "بسته شد",
}
RELATIONS_FA = {
    Relation.SAME: "همین ددلاین",
    Relation.MORE: "همهٔ ددلاین‌های این خبر را ندارد",
    Relation.DIFFERENT: "ددلاین دیگر",
    Relation.UNKNOWN: "ددلاین روشنی ندارد",
}
CHANGED_FA = "این خبر بعد از آن کارت عوض شده؛ کارت تازه را ببینید."


def callback_data(action: ReviewAction, article_id: int, version: str) -> str:
    return f"{CALLBACK_PREFIX}:{CODES[action]}:{article_id}:{version}"


def parse_callback(data: str | None) -> tuple[ReviewAction, int, str] | None:
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[0] != CALLBACK_PREFIX or parts[1] not in ACTION_CODES:
        return None
    return (ACTION_CODES[parts[1]], int(parts[2]), parts[3]) if parts[2].isdecimal() else None


def keyboard(article_id: int, version: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": text, "callback_data": callback_data(action, article_id, version)}
                for action, text in row
            ]
            for row in BUTTONS_FA
        ]
    }


class ReviewService:
    def __init__(
        self,
        config: AppConfig,
        posts: PostBuilder,
        opportunities: OpportunityService,
        guard: StudyGuard,
        *,
        ai_active: bool,
    ) -> None:
        self._cfg = config
        self._review = config.pipeline.review
        self._posts = posts
        self._opportunities = opportunities
        self._guard = guard
        self._ai_active = ai_active

    # ---------------------------------------------------------------- cards
    def recipients(self, ctx: RunContext) -> list[int]:
        if ctx.owner_id is not None and self._review.send_to == "owner":
            return [ctx.owner_id]
        return sorted(ctx.admin_ids)

    async def card_html(self, repos: Repositories, ctx: RunContext, article: Article) -> str:
        summary = await repos.summaries.get(article.summary_id)
        category = self._cfg.categories.get(article.category)
        deadlines = await repos.deadlines.current(article.id)
        return render_review_card(
            ReviewCard(
                article_id=article.id,
                reasons=reasons_fa(article.status_reason, self._cfg),
                issues=describe(GuardReport.from_dict(summary.guard)) if summary else [],
                preview=await self._posts.of(repos, article, ctx.now()),
                persian=summary is not None,
                source_name=self._posts.source_name(article),
                category_fa=category.name_fa if category else "—",
                original_title=article.title_original,
                original_url=self._posts.link(article),
                others=[
                    f"{e.source.name} ({'رسمی' if e.source.is_official else 'غیررسمی'}): "
                    f"{RELATIONS_FA[e.relation]}"
                    + "".join(f" «{d.raw}»" for d in e.deadlines.items[:2])
                    for e in await self._opportunities.evidence(repos, article)
                ],
                deadlines=list(dict.fromkeys(d.context or d.raw for d in deadlines.items)),
            )
        )

    async def send_cards(self, repos: Repositories, ctx: RunContext) -> int:
        await self.expire(repos, ctx)
        await self._close_outdated(repos, ctx)
        recipients = self.recipients(ctx)
        if not recipients:
            return 0
        sent = 0
        waiting = await repos.reviews.needing_cards(
            self._review.max_cards_per_run, wait_for_ai=self._ai_active
        )
        for article in waiting:
            if not await self.send_card(repos, ctx, article, recipients):
                await ctx.event(
                    repos,
                    "warning",
                    "review_card_undelivered",
                    article=article.id,
                    hint="the owner must open the bot and press Start once",
                )
                await repos.commit()
                break  # nobody can receive cards now: again in the next run
            sent += 1
        return sent

    async def send_card(
        self, repos: Repositories, ctx: RunContext, article: Article, recipients: list[int]
    ) -> bool:
        text, version = await self.card_html(repos, ctx, article), version_of(article)
        if ctx.dry_run or ctx.bot is None:
            # a preview only: nothing is recorded, so a real run still sends the card
            ctx.out(f"--- [review card] ---\n{text}\n")
            return True
        delivered = 0
        for chat_id in recipients:
            message_id = await self._send(ctx, chat_id, text, keyboard(article.id, version))
            if message_id is None:
                continue
            delivered += 1
            await self._remember(repos, ctx, article.id, "card", chat_id, message_id, version)
        await repos.commit()
        return delivered > 0

    async def _remember(
        self,
        repos: Repositories,
        ctx: RunContext,
        article_id: int,
        kind: str,
        chat_id: int,
        message_id: int,
        version: str,
    ) -> None:
        await repos.reviews.add(
            ReviewRequest(
                article_id=article_id,
                kind=kind,
                chat_id=chat_id,
                message_id=message_id,
                version=version,
                status="open",
                created_at=ctx.now(),
            )
        )

    async def _send(
        self, ctx: RunContext, chat_id: int, html_text: str, markup: dict[str, Any] | None
    ) -> int | None:
        if ctx.dry_run or ctx.bot is None:
            ctx.out(f"--- [message to an admin] ---\n{html_text}\n")
            return None
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if markup:
            payload["reply_markup"] = markup
        try:
            result = await ctx.bot.call("sendMessage", payload)
        except TelegramError as exc:  # e.g. an admin who never started the bot
            log.warning("review_message_failed", extra={"error": str(exc)[:200]})
            return None
        return int(result["message_id"])

    async def _close(
        self, repos: Repositories, ctx: RunContext, article_id: int, outcome: str, by: int | None
    ) -> None:
        """The buttons of every open card are replaced by the outcome."""
        for request in await repos.reviews.open_for(article_id):
            await self._close_one(repos, ctx, request, outcome, by)

    async def _close_one(
        self,
        repos: Repositories,
        ctx: RunContext,
        request: ReviewRequest,
        outcome: str,
        by: int | None,
    ) -> None:
        await repos.reviews.close(request, outcome, ctx.now(), by)
        if request.kind != "card" or ctx.bot is None or ctx.dry_run:
            return
        done = {"text": OUTCOME_FA.get(outcome, outcome), "callback_data": f"{CALLBACK_PREFIX}:x"}
        with contextlib.suppress(TelegramError):  # a deleted message: the decision stands
            await ctx.bot.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": request.chat_id,
                    "message_id": request.message_id,
                    "reply_markup": {"inline_keyboard": [[done]]},
                },
            )

    async def _close_outdated(self, repos: Repositories, ctx: RunContext) -> None:
        if ctx.dry_run:
            return
        for request, article in await repos.reviews.open_cards():
            if article.status != ArticleStatus.HELD.value:
                await self._close_one(repos, ctx, request, "closed", None)
            elif request.version != version_of(article):
                await self._close_one(repos, ctx, request, "changed", None)
        await repos.commit()

    async def _over(self, repos: Repositories, ctx: RunContext, article: Article) -> str | None:
        """Why a waiting item can no longer be published."""
        deadlines = await repos.deadlines.current(article.id)
        return over(article, deadlines, ctx.now(), self._review.max_wait_hours)

    async def expire(self, repos: Repositories, ctx: RunContext) -> int:
        expired = 0
        for article in await repos.articles.by_status(ArticleStatus.HELD, 500):
            reason = await self._over(repos, ctx, article)
            if reason is not None:
                await self._expire(repos, ctx, article, reason, None)
                expired += 1
        await repos.commit()
        return expired

    async def _expire(
        self, repos: Repositories, ctx: RunContext, article: Article, reason: str, by: int | None
    ) -> None:
        status = closed_as(article, ArticleStatus.EXPIRED)
        await repos.articles.set_status(article, status, ctx.now(), reason)
        await self._close(repos, ctx, article.id, "expired", by)

    # ---------------------------------------------------------------- decisions
    async def decide(
        self,
        repos: Repositories,
        ctx: RunContext,
        article_id: int,
        action: ReviewAction,
        admin_id: int,
        version: str | None = None,
    ) -> str:
        """Shared by the buttons (``version``: of the tapped card) and the commands, which count
        for the open card only. A short Persian answer."""
        if admin_id not in ctx.admin_ids:
            return "اجازهٔ این کار را ندارید."
        article = await repos.articles.get(article_id)
        if article is None:
            return "خبری با این شماره پیدا نشد."
        if article.status != ArticleStatus.HELD.value:
            return "این خبر منتظر تصمیم نیست."
        if action is ReviewAction.REJECT:
            reason = f"rejected by {admin_id}"
            status = closed_as(article, ArticleStatus.REJECTED)
            await repos.articles.set_status(article, status, ctx.now(), reason)
            await self._decided(repos, ctx, article, action, admin_id)
            return OUTCOME_FA[action]
        current = version_of(article)
        if version is not None and version != current:
            return CHANGED_FA
        if action is ReviewAction.EDIT and is_correction(article):
            return "متن اصلاحیه را خود ربات از منبع می‌سازد؛ فقط تأیید یا رد می‌شود."
        if action is ReviewAction.EDIT:
            asked = await self._ask_for_edit(repos, ctx, article, admin_id)
            return "متن تازه را در پاسخ به پیامم بنویسید." if asked else "پیام ویرایش فرستاده نشد."
        if version is None:
            shown = [r for r in await repos.reviews.open_for(article.id) if r.kind == "card"]
            if not any(r.version == current for r in shown):
                return f"اول کارت خبر را ببینید: /show {article.id}"
        over = await self._over(repos, ctx, article)
        if over is not None:
            await self._expire(repos, ctx, article, over, admin_id)
            await repos.commit()
            return "دیر شده: ددلاین گذشته یا خبر قدیمی است؛ منتشر نمی‌شود."
        article.approved_by, article.approved_at = admin_id, ctx.now()
        now_first = action is ReviewAction.PUBLISH
        source = self._cfg.source(article.source_id)
        priority = PUBLISH_NOW_PRIORITY if now_first else (source.priority if source else 50)
        await repos.articles.set_status(
            article, ArticleStatus.QUEUED, ctx.now(), f"{action.value} by {admin_id}"
        )
        await repos.jobs.enqueue(article.id, Stage.PUBLISH, ctx.now(), priority, reset=True)
        await self._decided(repos, ctx, article, action, admin_id)
        return OUTCOME_FA[action]

    async def _decided(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        action: ReviewAction,
        admin_id: int,
    ) -> None:
        await self._close(repos, ctx, article.id, action.value, admin_id)
        await repos.jobs.record(
            article.id,
            Stage.REVIEW,
            JobStatus.DONE,
            ctx.run_id,
            ctx.now(),
            details={"action": action.value, "by": admin_id},
        )
        await ctx.event(repos, "info", "review_decision", article=article.id, action=action.value)
        await repos.commit()

    # ---------------------------------------------------------------- edits
    async def _ask_for_edit(
        self, repos: Repositories, ctx: RunContext, article: Article, admin_id: int
    ) -> bool:
        summary = await repos.summaries.get(article.summary_id)
        current = (
            Draft.model_validate(summary.draft).as_lines() if summary else article.title_original
        )
        text = (
            f"✏️ <b>ویرایش خبر #{to_persian_digits(str(article.id))}</b>\n"
            "متن تازه را در پاسخ (Reply) به همین پیام بفرستید. خط اول تیتر است و خط‌های بعد خلاصه. "
            f"خطی که با «{FUNDING_LABEL}» یا «{CONDITION_LABEL}» شروع شود در سطر خودش می‌نشیند. "
            "کشور، ددلاین، منبع و جملهٔ پایانی را ربات می‌گذارد.\n\n"
            f"<code>{esc(current[:3000])}</code>"
        )
        reply = {"force_reply": True, "input_field_placeholder": "متن تازه"}
        message_id = await self._send(ctx, admin_id, text, reply)
        if message_id is None:
            return False
        version = version_of(article)
        await self._remember(repos, ctx, article.id, "edit_prompt", admin_id, message_id, version)
        await repos.commit()
        return True

    async def on_edit_reply(
        self, repos: Repositories, ctx: RunContext, message: Message
    ) -> str | None:
        """None when the message is not a reply to one of our edit prompts."""
        reply = message.reply_to_message
        if reply is None:
            return None
        chat_id = message.chat.id
        request = await repos.reviews.edit_prompt(chat_id, reply.message_id)
        if request is None:
            return None
        article = await repos.articles.get(request.article_id)
        if article is None or article.status != ArticleStatus.HELD.value:
            await repos.reviews.close(request, "closed", ctx.now(), chat_id)
            await repos.commit()
            await self._send(ctx, chat_id, "این خبر دیگر منتظر تصمیم نیست.", None)
            return "review:edit_too_late"
        draft = Draft.from_lines(message.body)
        if draft is None:
            hint = "خط اول تیتر و دست‌کم یک خط خلاصه لازم است. دوباره در پاسخ به همان پیام بفرستید."
            await self._send(ctx, chat_id, hint, None)
            return "review:edit_invalid"
        await self._save_edit(repos, ctx, article, draft, chat_id)
        await repos.commit()
        return "review:edited"

    async def _save_edit(
        self, repos: Repositories, ctx: RunContext, article: Article, draft: Draft, admin_id: int
    ) -> None:
        source = source_text(article, self._cfg.pipeline.ai.max_input_chars_per_article)
        report = self._guard.check(
            draft,
            source,
            article.language,
            countries=article.countries,
            levels=article.levels,
            by_human=True,
        )
        summary = await repos.summaries.add(
            Summary(
                article_id=article.id,
                language=self._cfg.pipeline.ai.output_language,
                origin=SummaryOrigin.HUMAN.value,
                prompt_version="human",
                draft=draft.model_dump(),
                guard=report.as_dict(),
                valid=report.passed,
                created_by=admin_id,
                created_at=ctx.now(),
            )
        )
        article.summary_id = summary.id
        await repos.jobs.drop(article.id, [Stage.AI])  # an AI text may not replace the owner's
        await repos.articles.set_status(
            article,
            ArticleStatus.HELD,
            ctx.now(),
            join_reasons(HUMAN_EDIT, article.status_reason),
        )
        await self._close(repos, ctx, article.id, "edited", admin_id)

    # ---------------------------------------------------------------- taps
    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        if query.from_user.id not in ctx.admin_ids:
            return "ignored:not_admin"
        parsed = parse_callback(query.data)
        if parsed is None:
            await answer_callback(ctx, query.id, "")
            return "ignored:callback"
        action, article_id, version = parsed
        answer = await self.decide(repos, ctx, article_id, action, query.from_user.id, version)
        await answer_callback(ctx, query.id, answer)
        return f"review:{action.value}"


async def answer_callback(ctx: RunContext, query_id: str, text: str) -> None:
    """Often too late (the next run): Telegram then refuses, and the decision stands."""
    if ctx.dry_run or ctx.bot is None:
        return
    with contextlib.suppress(TelegramError):
        await ctx.bot.call(
            "answerCallbackQuery", {"callback_query_id": query_id, "text": text[:190]}
        )
