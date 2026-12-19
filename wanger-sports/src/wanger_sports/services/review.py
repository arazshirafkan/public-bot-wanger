"""Basic human review (spec C9): review cards in the admins' private chats. From the core.

A card shows why the item needs a human, its scores, the guard's issues and the exact post that
would be published, with ✅ تأیید · 📤 انتشار فوری · ✏️ ویرایش · ❌ رد. The bot has no server, so
taps and edits are read on the next run (getUpdates; ADR-013) — the card says so.

- Approve → queued (published in importance order). Publish now → queued ahead of everything.
- Edit → the bot asks for the new text as a reply; the reply becomes a human summary and a new
  card is sent (it still needs Approve/Publish).
- Every card of an item is closed (buttons replaced by the outcome) when anyone decides.
- Waiting items expire with the same age limit as publishing (spec B3: never old news).
- Only ids in WANGER_SPORTS_OWNER_ID / WANGER_SPORTS_ADMIN_IDS may decide (spec A4).
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from wanger_sports.adapters.telegram.client import TelegramError
from wanger_sports.adapters.telegram.types import CallbackQuery, Message
from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import Article, ReviewRequest, Summary
from wanger_sports.domain import guard as guard_layer1
from wanger_sports.domain.editorial import EVENT_FA, reason_fa
from wanger_sports.domain.enums import (
    ArticleStatus,
    JobStatus,
    ReviewAction,
    Stage,
    SummaryOrigin,
)
from wanger_sports.domain.freshness import too_old
from wanger_sports.domain.guard import GuardReport
from wanger_sports.domain.scoring import confidence, label, story_inputs
from wanger_sports.domain.summary import SummaryDraft
from wanger_sports.domain.text import normalize_for_match
from wanger_sports.domain.transfer import LEVEL_FA
from wanger_sports.formatting.telegram_html import esc
from wanger_sports.formatting.templates_fa import (
    ReviewCard,
    contradiction_line,
    render_review_card,
)
from wanger_sports.services.context import RunContext
from wanger_sports.services.posts import PostBuilder

log = logging.getLogger("wanger_sports.review")

CALLBACK_PREFIX = "rv"
ACTION_CODES = {
    "a": ReviewAction.APPROVE,
    "p": ReviewAction.PUBLISH,
    "e": ReviewAction.EDIT,
    "r": ReviewAction.REJECT,
}
CODES = {action: code for code, action in ACTION_CODES.items()}
PUBLISH_NOW_PRIORITY = 1000
DECIDABLE = {
    ArticleStatus.PENDING_REVIEW.value,
    ArticleStatus.HELD.value,
    ArticleStatus.QUEUED.value,
}
OUTCOME_FA: dict[Any, str] = {
    ReviewAction.APPROVE: "✅ تأیید شد — در صف انتشار",
    ReviewAction.PUBLISH: "📤 در اجرای بعدی منتشر می‌شود",
    ReviewAction.REJECT: "❌ رد شد",
    "edited": "✏️ ویرایش شد — کارت تازه فرستاده شد",
    "expired": "⌛ منقضی شد (خبر قدیمی شد)",
    "closed": "بسته شد",
}


def callback_data(action: ReviewAction, article_id: int) -> str:
    return f"{CALLBACK_PREFIX}:{CODES[action]}:{article_id}"


def parse_callback(data: str | None) -> tuple[ReviewAction, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX or parts[1] not in ACTION_CODES:
        return None
    try:
        return ACTION_CODES[parts[1]], int(parts[2])
    except ValueError:
        return None


def keyboard(article_id: int, *, has_text: bool) -> dict[str, Any]:
    first = []
    if has_text:
        first = [
            {"text": "✅ تأیید", "callback_data": callback_data(ReviewAction.APPROVE, article_id)},
            {
                "text": "📤 انتشار فوری",
                "callback_data": callback_data(ReviewAction.PUBLISH, article_id),
            },
        ]
    second = [
        {"text": "✏️ ویرایش", "callback_data": callback_data(ReviewAction.EDIT, article_id)},
        {"text": "❌ رد", "callback_data": callback_data(ReviewAction.REJECT, article_id)},
    ]
    return {"inline_keyboard": [row for row in (first, second) if row]}


def parse_edit(text: str) -> tuple[str, str, list[str]] | None:
    """An admin's text: first line = title, then paragraphs; trailing "•"/"-" lines = key points."""
    lines = [line.rstrip() for line in text.strip().splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    if len(lines) < 2:
        return None
    title, rest = lines[0].strip(), lines[1:]
    points: list[str] = []
    while rest and rest[-1].strip().startswith(("•", "-", "*")):
        points.insert(0, rest.pop().strip().lstrip("•-* ").strip())
    while rest and not rest[-1].strip():
        rest.pop()
    body = "\n".join(rest).strip()
    if not body:
        return None
    return title, body, points


class ReviewService:
    def __init__(self, config: AppConfig, posts: PostBuilder) -> None:
        self._cfg = config
        self._review = config.editorial.review
        self._posts = posts

    # ---------------------------------------------------------------- cards
    def recipients(self, ctx: RunContext) -> list[int]:
        if ctx.owner_id is None:
            return sorted(ctx.admin_ids)
        if self._review.send_to == "owner":
            return [ctx.owner_id]
        return [ctx.owner_id, *sorted(i for i in ctx.admin_ids if i != ctx.owner_id)]

    async def card_html(self, repos: Repositories, article: Article) -> tuple[str, bool]:
        summary = await repos.summaries.get(article.summary_id)
        preview = await self._posts.build(repos, article)
        report = GuardReport.from_dict(summary.guard if summary else None)
        sport = self._cfg.sports.get(article.sport)
        scores = article.scores or {}
        transfer_note = None
        lowered = scores.get("transfer_lowered_from")
        if lowered and summary is not None:
            level = ((summary.draft or {}).get("transfer") or {}).get("level", "rumor")
            transfer_note = (
                f"سطح پیشنهادی AI «{LEVEL_FA.get(lowered, lowered)}» بود؛ شاهد منبع فقط "
                f"«{LEVEL_FA.get(level, level)}» را نشان می‌دهد."
            )
        names = []
        if summary is not None:
            for entity in (summary.draft or {}).get("entities") or []:
                key = normalize_for_match(str(entity.get("original", "")))
                row = await repos.glossary.by_key(key) if key else None
                if row is not None and not row.verified_by_human:
                    names.append(f"{row.original_name} → {row.name_fa} (#{row.id})")
        card = ReviewCard(
            article_id=article.id,
            reason=reason_fa(article.review_reason),
            importance=article.importance_score,
            confidence=article.confidence_score,
            confidence_label=(
                label(article.confidence_score, self._cfg.pipeline.scoring)
                if article.confidence_score is not None
                else None
            ),
            source_name=self._posts.source_name(article),
            sport_fa=sport.name_fa if sport else None,
            event_fa=EVENT_FA.get(article.event_type or "", None),
            issues=guard_layer1.describe(report),
            preview=preview,
            original_title=article.title_original,
            original_url=self._posts.link(article),
            transfer_note=transfer_note,
            names_to_check=names,
            contradictions=await self._contradictions(repos, article),
        )
        return render_review_card(card, self._review.preview_chars), preview is not None

    @staticmethod
    async def _contradictions(repos: Repositories, article: Article) -> list[str]:
        story = await repos.stories.get(article.story_id)
        if story is None:
            return []
        return [contradiction_line(c) for c in story.contradictions]

    async def send_cards(self, repos: Repositories, ctx: RunContext) -> int:
        await self.expire(repos, ctx)
        cap = self._review.max_cards_per_run
        recipients = self.recipients(ctx)
        if cap == 0 or not recipients:
            return 0
        sent = 0
        for article in await repos.reviews.needing_cards(cap):
            html_text, has_text = await self.card_html(repos, article)
            markup = keyboard(article.id, has_text=has_text)
            if ctx.dry_run or ctx.bot is None:
                # a preview only: nothing recorded, so the real run still sends the card
                ctx.out(f"--- [review card → admins] ---\n{html_text}\n")
                sent += 1
                continue
            delivered = 0
            for admin in recipients:
                message_id = await self._send(ctx, admin, html_text, markup)
                if message_id is None:
                    continue
                delivered += 1
                await repos.reviews.add(
                    ReviewRequest(
                        article_id=article.id,
                        kind="card",
                        admin_id=admin,
                        chat_id=admin,
                        message_id=message_id,
                        status="open",
                        created_at=ctx.now(),
                    )
                )
            await repos.jobs.record(
                article.id,
                Stage.REVIEW,
                JobStatus.DONE if delivered else JobStatus.FAILED,
                ctx.run_id,
                ctx.now(),
                details={"cards": delivered},
            )
            await repos.commit()
            if delivered:
                sent += 1
            else:
                await ctx.event(
                    repos,
                    "warning",
                    "review_card_undelivered",
                    article=article.id,
                    hint="each admin must open the bot and press Start once",
                )
                await repos.commit()
                break  # nobody can receive cards now: try again next run
        return sent

    async def _send(
        self, ctx: RunContext, chat_id: int, html_text: str, markup: dict[str, Any] | None
    ) -> int | None:
        if ctx.dry_run or ctx.bot is None:
            ctx.out(f"--- [message to {chat_id}] ---\n{html_text}\n")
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
            log.warning("review_message_failed", extra={"chat_id": chat_id, "error": str(exc)})
            return None
        return int(result["message_id"])

    async def _close_cards(
        self, repos: Repositories, ctx: RunContext, article_id: int, outcome: str, by: int | None
    ) -> None:
        text = OUTCOME_FA.get(outcome, outcome)  # ReviewAction is a StrEnum: same keys
        for request in await repos.reviews.open_for(article_id):
            await repos.reviews.close(request, outcome, ctx.now(), by)
            if request.kind != "card" or request.message_id is None or ctx.bot is None:
                continue
            # the buttons are replaced by the outcome; a deleted message: the decision stands
            with contextlib.suppress(TelegramError):
                await ctx.bot.call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": request.chat_id,
                        "message_id": request.message_id,
                        "reply_markup": {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": text,
                                        "callback_data": f"{CALLBACK_PREFIX}:x:{article_id}",
                                    }
                                ]
                            ]
                        },
                    },
                )

    async def expire(self, repos: Repositories, ctx: RunContext) -> int:
        """Spec B3: an item that became too old to publish stops waiting."""
        now = ctx.now()
        max_age = self._cfg.pipeline.publish.max_article_age_hours
        expired = 0
        for status in (ArticleStatus.PENDING_REVIEW, ArticleStatus.HELD):
            for article in await repos.articles.by_status(status, 500):
                if too_old(article.effective_at, now, max_age):
                    await repos.articles.set_status(
                        article, ArticleStatus.EXPIRED, now, "too old while waiting for a human"
                    )
                    await self._close_cards(repos, ctx, article.id, "expired", None)
                    expired += 1
        await repos.commit()
        return expired

    # ---------------------------------------------------------------- decisions
    async def decide(
        self,
        repos: Repositories,
        ctx: RunContext,
        article_id: int,
        action: ReviewAction,
        admin_id: int,
    ) -> str:
        """Shared by the buttons and /approve /reject /publish. A short Persian answer."""
        if admin_id not in ctx.admin_ids:
            return "اجازهٔ این کار را ندارید."
        article = await repos.articles.get(article_id)
        if article is None:
            return "خبری با این شماره پیدا نشد."
        if article.status not in DECIDABLE:
            return f"این خبر دیگر منتظر تصمیم نیست (وضعیت: {article.status})."
        now = ctx.now()
        if action is ReviewAction.EDIT:
            await self._ask_for_edit(repos, ctx, article, admin_id)
            return "✏️ متن تازه را در پاسخ (Reply) به پیامی که فرستادم بنویسید."
        if action is ReviewAction.REJECT:
            article.review_reason = f"rejected by {admin_id}"
            await repos.articles.set_status(
                article, ArticleStatus.REJECTED, now, f"rejected by {admin_id}"
            )
            await self._close_cards(repos, ctx, article.id, action.value, admin_id)
            await self._log(repos, ctx, article, action, admin_id)
            await repos.commit()
            return OUTCOME_FA[action]
        if article.summary_id is None:
            return "متن فارسی آماده نیست؛ اول «✏️ ویرایش» را بزنید و متن را بنویسید."
        if too_old(article.effective_at, now, self._cfg.pipeline.publish.max_article_age_hours):
            await repos.articles.set_status(article, ArticleStatus.EXPIRED, now, "too old")
            await self._close_cards(repos, ctx, article.id, "expired", admin_id)
            await repos.commit()
            return "این خبر قدیمی شده و دیگر منتشر نمی‌شود."
        self._rescore_human(article)
        article.approved_by = admin_id
        article.approved_at = now
        article.review_reason = None
        priority = (
            PUBLISH_NOW_PRIORITY
            if action is ReviewAction.PUBLISH
            else (article.importance_score or 50)
        )
        await repos.articles.set_status(
            article, ArticleStatus.QUEUED, now, f"{action.value} by {admin_id}"
        )
        await repos.jobs.enqueue(article.id, Stage.PUBLISH, now, priority, reset=True)
        await self._close_cards(repos, ctx, article.id, action.value, admin_id)
        await self._log(repos, ctx, article, action, admin_id)
        await repos.commit()
        return OUTCOME_FA[action]

    def _rescore_human(self, article: Article) -> None:
        """A human checked it: the guard component counts as "human" (the story's independent
        sources still count; a contradiction stays a cap until the sources agree)."""
        source = self._cfg.source(article.source_id)
        conf = confidence(
            reliability=source.reliability_score if source else 50,
            source_type=source.source_type if source else None,
            guard_state="human",
            cfg=self._cfg.pipeline.scoring,
            **story_inputs(article.scores),
        )
        article.confidence_score = conf.value
        article.scores = {**(article.scores or {}), "confidence": conf.as_dict()}

    async def _log(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        action: ReviewAction,
        admin_id: int,
    ) -> None:
        await repos.jobs.record(
            article.id,
            Stage.REVIEW,
            JobStatus.DONE,
            ctx.run_id,
            ctx.now(),
            details={"action": action.value, "by": admin_id},
        )
        await ctx.event(
            repos,
            "info",
            "review_decision",
            article_id=article.id,
            action=action.value,
            admin=admin_id,
        )

    async def _ask_for_edit(
        self, repos: Repositories, ctx: RunContext, article: Article, admin_id: int
    ) -> None:
        summary = await repos.summaries.get(article.summary_id)
        current = ""
        if summary is not None:
            current = "\n".join(
                [summary.title, "", summary.summary, *(f"• {p}" for p in summary.key_points or [])]
            )
        else:
            current = article.title_original
        text = (
            f"✏️ <b>ویرایش خبر #{article.id}</b>\n"
            "متن تازه را در پاسخ (Reply) به همین پیام بفرستید: خط اول عنوان، بعد متن خبر؛ "
            "خط‌هایی که با • شروع شوند نکته‌های کلیدی‌اند.\n\n"
            f"<code>{esc(current[:3000])}</code>"
        )
        message_id = None
        if not ctx.dry_run and ctx.bot is not None:
            try:
                result = await ctx.bot.call(
                    "sendMessage",
                    {
                        "chat_id": admin_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "reply_markup": {
                            "force_reply": True,
                            "input_field_placeholder": "متن تازه",
                        },
                    },
                )
                message_id = int(result["message_id"])
            except TelegramError as exc:
                log.warning("edit_prompt_failed", extra={"error": str(exc)[:200]})
                return
        else:
            ctx.out(f"--- [edit prompt to {admin_id}] ---\n{text}\n")
        await repos.reviews.add(
            ReviewRequest(
                article_id=article.id,
                kind="edit_prompt",
                admin_id=admin_id,
                chat_id=admin_id,
                message_id=message_id,
                status="open",
                created_at=ctx.now(),
            )
        )
        await repos.commit()

    # ---------------------------------------------------------------- updates
    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        if query.from_user.id not in ctx.admin_ids:
            await self._answer(ctx, query.id, "اجازهٔ این کار را ندارید.")
            return "ignored:not_admin"
        parsed = parse_callback(query.data)
        if parsed is None:
            await self._answer(ctx, query.id, "")
            return "ignored:callback"
        action, article_id = parsed
        answer = await self.decide(repos, ctx, article_id, action, query.from_user.id)
        await self._answer(ctx, query.id, answer)
        return f"review:{action.value}"

    async def _answer(self, ctx: RunContext, query_id: str, text: str) -> None:
        if ctx.dry_run or ctx.bot is None:
            return
        # answered too late (the next run): Telegram refuses, the decision stands
        with contextlib.suppress(TelegramError):
            await ctx.bot.call(
                "answerCallbackQuery", {"callback_query_id": query_id, "text": text[:190]}
            )

    async def on_edit_reply(
        self, repos: Repositories, ctx: RunContext, message: Message
    ) -> str | None:
        """None when the message is not a reply to one of our edit prompts."""
        reply = message.reply_to_message
        if reply is None:
            return None
        request = await repos.reviews.edit_prompt(message.chat.id, reply.message_id)
        if request is None:
            return None
        article = await repos.articles.get(request.article_id)
        parsed = parse_edit(message.body)
        if article is None or article.status not in DECIDABLE:
            await repos.reviews.close(request, "closed", ctx.now(), message.chat.id)
            await repos.commit()
            return "review:edit_too_late"
        if parsed is None:
            await self._send(
                ctx,
                message.chat.id,
                "متن کوتاه است: خط اول عنوان و حداقل یک خط متن لازم است. "
                "دوباره در پاسخ به همان پیام بفرستید.",
                None,
            )
            return "review:edit_invalid"
        await self._save_edit(repos, ctx, article, parsed, message.chat.id)
        await repos.reviews.close(request, "edited", ctx.now(), message.chat.id)
        await repos.commit()
        return "review:edited"

    async def _save_edit(
        self,
        repos: Repositories,
        ctx: RunContext,
        article: Article,
        parsed: tuple[str, str, list[str]],
        admin_id: int,
    ) -> None:
        title, body, points = parsed
        now = ctx.now()
        previous = await repos.summaries.get(article.summary_id)
        base = dict(previous.draft or {}) if previous is not None else {}
        # the human's text replaces the AI's; the AI's quotes/claims no longer describe it
        base.update(
            {"title": title, "summary": body, "key_points": points, "quotes": [], "claims": []}
        )
        draft = SummaryDraft.model_validate(base)
        source = "\n\n".join(
            (article.title_original, article.description_original, article.content_original)
        )
        # advisory only: a human wrote it and a human approves it, but the card shows mismatches
        report = guard_layer1.check(draft, source, self._cfg.pipeline.guard)
        summary = await repos.summaries.add(
            Summary(
                article_id=article.id,
                language=self._cfg.pipeline.ai.output_language,
                origin=SummaryOrigin.HUMAN.value,
                prompt_version="human",
                model=None,
                source_hash=previous.source_hash if previous else "human",
                title=draft.title,
                summary=draft.summary,
                key_points=draft.key_points,
                event_type=article.event_type,
                draft=draft.model_dump(),
                insufficient=False,
                guard=report.as_dict(),
                valid=True,
                created_by=admin_id,
                created_at=now,
            )
        )
        article.summary_id = summary.id
        self._rescore_human(article)
        article.review_reason = "human_edit"
        await repos.articles.set_status(article, ArticleStatus.PENDING_REVIEW, now, "human_edit")
        await self._close_cards(repos, ctx, article.id, "edited", admin_id)
