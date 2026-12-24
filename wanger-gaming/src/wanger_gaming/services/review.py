"""Human review: cards in the admins' private chats.

A card shows why the item needs a human, its scores, the problems the checks found, the original
title and link, and the English base post, with ✅ تأیید · 📤 انتشار فوری · ✏️ ویرایش · ❌ رد.
What the admin approves is the base text; every active language is translated from it.

- Approve → queued in order of importance. Publish now → ahead of everything.
- Edit → the bot asks for a new ENGLISH text as a reply. It becomes a new base text, so every
  language is translated again from it; a new card is sent. A queued item is taken out of every
  queue first, and once a language has it the edit is refused.
- A rumour can only be published with a word of doubt in it, whoever wrote the text.
- Every card of an item is closed when anyone decides. Waiting items expire like all others.
- Only the owner and the ids in WANGER_GAMING_ADMIN_IDS may decide.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Sequence
from typing import Any

from wanger_gaming.adapters.telegram.client import TelegramError
from wanger_gaming.adapters.telegram.types import CallbackQuery, Message
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article, BaseTextRow, ReviewRequest
from wanger_gaming.domain import guard
from wanger_gaming.domain.base_text import BaseDraft, Certainty
from wanger_gaming.domain.editorial import EVENT_FA, reason_fa
from wanger_gaming.domain.enums import (
    OPEN_DELIVERIES,
    ArticleStatus,
    DeliveryStatus,
    ReviewAction,
    Stage,
)
from wanger_gaming.domain.freshness import too_old
from wanger_gaming.domain.guard import GuardReport
from wanger_gaming.domain.normalize import url_policy
from wanger_gaming.domain.text import to_persian_digits, truncate
from wanger_gaming.domain.urls import clean_link
from wanger_gaming.formatting.post import difference_line
from wanger_gaming.formatting.telegram_html import esc, link
from wanger_gaming.services.ai_stage import BaseTextStage, source_text
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.deliver import DeliveryService
from wanger_gaming.services.editorial import BREAKING_PRIORITY, mark_breaking
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.publish import settle
from wanger_gaming.services.releases import record
from wanger_gaming.services.stories import SPLIT, lead_confidence

log = logging.getLogger("wanger_gaming.review")

CALLBACK_PREFIX = "rv"
ACTION_CODES = {
    "a": ReviewAction.APPROVE,
    "p": ReviewAction.PUBLISH,
    "e": ReviewAction.EDIT,
    "r": ReviewAction.REJECT,
}
CODES = {action: code for code, action in ACTION_CODES.items()}
PUBLISH_NOW_PRIORITY = 1000
SPLIT_PRIORITY = 100
WAITING = {ArticleStatus.PENDING_REVIEW.value, ArticleStatus.HELD.value}
DECIDABLE = {
    ArticleStatus.PENDING_REVIEW.value,
    ArticleStatus.HELD.value,
    ArticleStatus.QUEUED.value,
}
#: what even an admin's own text may not have: it could not be translated or published
BLOCKING = frozenset({"empty", "too_long", "forbidden_markup", "not_english", "rumor_as_fact"})
OUTCOME_FA: dict[str, str] = {
    ReviewAction.APPROVE: "✅ تأیید شد — در صف ترجمه و انتشار",
    ReviewAction.PUBLISH: "📤 جلوتر از همه ترجمه و منتشر می‌شود",
    ReviewAction.REJECT: "❌ رد شد",
    "edited": "✏️ ویرایش شد — کارت تازه می‌آید",
    "merged": "🧩 در خبر دیگری از همین ماجرا ادغام شد",
    "split": "🧩 جدا شد — کارت تازه می‌آید",
    "expired": "⌛ منقضی شد (خبر قدیمی شد)",
}
NOT_ALLOWED = "اجازهٔ این کار را ندارید."
NO_DOUBT = (
    "این خبر شایعه است و متن انگلیسی آن را قطعی نوشته. اول «✏️ ویرایش» را بزنید و در عنوان یا متن "
    "بنویسید که تأیید نشده (مثلاً reportedly یا rumor)."
)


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
    def button(text: str, action: ReviewAction) -> dict[str, str]:
        return {"text": text, "callback_data": callback_data(action, article_id)}

    rows = [[button("✏️ ویرایش", ReviewAction.EDIT), button("❌ رد", ReviewAction.REJECT)]]
    if has_text:
        rows.insert(
            0,
            [
                button("✅ تأیید", ReviewAction.APPROVE),
                button("📤 انتشار فوری", ReviewAction.PUBLISH),
            ],
        )
    return {"inline_keyboard": rows}


def parse_edit(text: str) -> tuple[str, str] | None:
    """An admin's text: the first line is the title, the rest the summary."""
    title, _, rest = text.strip().partition("\n")
    summary = "\n".join(line.strip() for line in rest.splitlines() if line.strip())
    return (title.strip(), summary) if title.strip() and summary else None


class ReviewService:
    def __init__(
        self,
        config: AppConfig,
        base: BaseTextStage,
        delivery: DeliveryService,
        rules: Rules,
        languages: Sequence[str],
    ) -> None:
        self._cfg = config
        self._base = base
        self._delivery = delivery
        self._rules = rules
        self._languages = list(languages)

    def _too_old(self, article: Article, ctx: RunContext) -> bool:
        limit = self._cfg.pipeline.publish.max_article_age_hours
        return too_old(article.effective_at, ctx.now(), limit)

    # ---------------------------------------------------------------- cards
    def recipients(self, ctx: RunContext) -> list[int]:
        others = sorted(i for i in ctx.admin_ids if i != ctx.owner_id)
        if ctx.owner_id is None:
            return others
        only_owner = self._cfg.editorial.review.send_to == "owner"
        return [ctx.owner_id] if only_owner else [ctx.owner_id, *others]

    async def card_html(self, repos: Repositories, article: Article) -> tuple[str, bool]:
        fa = to_persian_digits
        base = await repos.texts.base(article.base_text_id)
        source = self._cfg.source(article.source_id)
        limit = self._cfg.editorial.review.preview_chars
        preview = await self._delivery.render(repos, article, "en", limit=limit)
        lines = [
            f"🧐 <b>نیاز به تصمیم — خبر #{article.id}</b>",
            f"دلیل: {esc(reason_fa(article.review_reason))}",
            f"نوع: {esc(EVENT_FA.get(article.event_type, article.event_type))}",
        ]
        if article.importance_score is not None and article.confidence_score is not None:
            lines.append(
                f"اهمیت: {fa(str(article.importance_score))} · "
                f"اطمینان: {fa(str(article.confidence_score))}"
            )
        issues = guard.describe(GuardReport.from_dict(base.guard if base else None))
        if issues:
            lines += ["", "⚠️ <b>ایرادهای بررسی</b>", *(f"• {esc(i)}" for i in issues)]
        lines += await self._story_lines(repos, article)
        url = clean_link(article.url, url_policy(self._cfg.pipeline.dedup))
        lines += [
            "",
            f"خبر اصلی: {link(url, truncate(article.title_original, 200))}",
            f"منبع: {esc(source.name if source else article.source_id)}",
            "",
        ]
        if preview is None:
            lines.append("متن انگلیسی ساخته نشد؛ با «✏️ ویرایش» خودتان بنویسید.")
        else:
            languages = "، ".join(self._cfg.languages.languages[c].native for c in self._languages)
            lines += ["<b>متن مبنای انگلیسی</b>", "", preview, ""]
            lines.append(f"بعد از تأیید برای این زبان‌ها ترجمه می‌شود: {esc(languages or '—')}")
        return "\n".join(lines), preview is not None

    async def _story_lines(self, repos: Repositories, article: Article) -> list[str]:
        story = await repos.stories.get(article.story_id)
        if story is None or len(story.reports) < 2:
            return []
        fa = to_persian_digits
        lines = [
            "",
            f"🧩 ماجرا #{story.id}: {fa(str(len(story.reports)))} گزارش، "
            f"{fa(str(story.independent_sources))} منبع مستقل"
            + (" · منبع رسمی هم گفته" if story.confirmed else ""),
        ]
        if story.lead_article_id != article.id:
            lines.append(
                f"خبر اصلی ماجرا: #{story.lead_article_id}: {esc(truncate(story.title, 120))}"
            )
        if line := difference_line(self._rules["fa"], story.contradictions):
            lines.append(line)
        return lines

    async def send_cards(self, repos: Repositories, ctx: RunContext) -> int:
        await self.expire(repos, ctx)
        for article_id in await repos.reviews.open_for_status(ArticleStatus.MERGED):
            await self._close_cards(repos, ctx, article_id, "merged", None)
        await repos.commit()
        recipients = self.recipients(ctx)
        cap = self._cfg.editorial.review.max_cards_per_run
        if cap == 0 or (not recipients and not ctx.dry_run):
            return 0
        sent = 0
        for article in await repos.reviews.needing_cards(cap):
            text, has_text = await self.card_html(repos, article)
            if ctx.dry_run or ctx.bot is None:  # a preview only: nothing is recorded
                ctx.out(f"--- [review card] ---\n{text}\n")
                sent += 1
                continue
            delivered = 0
            for admin in recipients:
                markup = keyboard(article.id, has_text=has_text)
                message_id = await self._send(ctx, admin, text, markup)
                if message_id is not None:
                    delivered += 1
                    await self._remember(repos, ctx, article.id, "card", admin, message_id)
            if not delivered:
                await ctx.event(
                    repos,
                    "warning",
                    "review_card_undelivered",
                    article=article.id,
                    hint="each admin must open the bot and press Start once",
                )
                await repos.commit()
                break  # nobody can receive cards now: try again next run
            await repos.commit()
            sent += 1
        return sent

    @staticmethod
    async def _remember(
        repos: Repositories, ctx: RunContext, article_id: int, kind: str, admin: int, message: int
    ) -> None:
        await repos.reviews.add(
            ReviewRequest(
                article_id=article_id,
                kind=kind,
                chat_id=admin,
                message_id=message,
                status="open",
                created_at=ctx.now(),
            )
        )

    async def _send(
        self, ctx: RunContext, chat_id: int, text: str, markup: dict[str, Any] | None = None
    ) -> int | None:
        if ctx.bot is None:
            return None
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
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

    async def _close_cards(
        self, repos: Repositories, ctx: RunContext, article_id: int, outcome: str, by: int | None
    ) -> None:
        for request in await repos.reviews.open_for(article_id):
            await repos.reviews.close(request, outcome, ctx.now(), by)
            if request.kind != "card" or request.message_id is None or ctx.bot is None:
                continue
            button = {
                "text": OUTCOME_FA.get(outcome, outcome),
                "callback_data": f"{CALLBACK_PREFIX}:x:{article_id}",
            }
            # the outcome replaces the buttons; a deleted message: the decision stands
            with contextlib.suppress(TelegramError):
                await ctx.bot.call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": request.chat_id,
                        "message_id": request.message_id,
                        "reply_markup": {"inline_keyboard": [[button]]},
                    },
                )

    async def expire(self, repos: Repositories, ctx: RunContext) -> None:
        for status in (ArticleStatus.PENDING_REVIEW, ArticleStatus.HELD):
            for article in await repos.articles.by_status(status, 500):
                if self._too_old(article, ctx):
                    await self._expire(repos, ctx, article, None)
        await repos.commit()

    async def _expire(
        self, repos: Repositories, ctx: RunContext, article: Article, by: int | None
    ) -> None:
        reason = "too old while waiting for a human"
        await repos.articles.set_status(article, ArticleStatus.EXPIRED, ctx.now(), reason)
        await self._close_cards(repos, ctx, article.id, "expired", by)

    # ---------------------------------------------------------------- decisions
    async def decide(
        self,
        repos: Repositories,
        ctx: RunContext,
        article_id: int,
        action: ReviewAction,
        admin_id: int,
    ) -> str:
        """Shared by the buttons and /approve /publish /edit /reject. A short Persian answer."""
        if admin_id not in ctx.admin_ids:
            return NOT_ALLOWED
        article = await repos.articles.get(article_id)
        if article is None:
            return "خبری با این شماره پیدا نشد."
        if article.status not in DECIDABLE:
            return f"این خبر دیگر منتظر تصمیم نیست (وضعیت: {article.status})."
        now = ctx.now()
        if self._too_old(article, ctx):
            await repos.deliveries.withdraw(article.id)
            await self._expire(repos, ctx, article, admin_id)
            await repos.commit()
            return "این خبر قدیمی شده و دیگر منتشر نمی‌شود."
        if action is ReviewAction.EDIT:
            return await self._ask_for_edit(repos, ctx, article, admin_id)
        if action is ReviewAction.REJECT:
            if not await self._withdraw(repos, article):
                for row in await repos.deliveries.of(article.id):
                    if row.status in OPEN_DELIVERIES:
                        await repos.deliveries.set(row, DeliveryStatus.REJECTED, now, "by_admin")
                await settle(repos, article, now)
                await self._close_cards(repos, ctx, article.id, action.value, admin_id)
                await repos.commit()
                return "در بعضی زبان‌ها منتشر شده بود؛ بقیهٔ زبان‌ها متوقف شدند."
            await repos.releases.forget(article.id)
            await self._base.stories.rejected(repos, article)
            article.review_reason = f"rejected by {admin_id}"
            await repos.articles.set_status(
                article, ArticleStatus.REJECTED, now, article.review_reason
            )
        else:
            base = await repos.texts.base(article.base_text_id)
            if base is None:
                return "متن انگلیسی آماده نیست؛ اول «✏️ ویرایش» را بزنید و متن را بنویسید."
            draft = BaseDraft(title=base.title, summary=base.summary)
            if article.certainty == Certainty.RUMOR and not guard.hedged(draft, self._rules["en"]):
                return NO_DOUBT
            urgent = action is ReviewAction.PUBLISH
            priority = PUBLISH_NOW_PRIORITY if urgent else (article.importance_score or 50)
            await self._rescore_human(repos, article)
            if await mark_breaking(repos, self._cfg, article, now):
                priority = max(priority, BREAKING_PRIORITY)
            await record(repos, self._cfg, article, base)
            article.approved_by, article.approved_at = admin_id, now
            article.review_reason = None
            await repos.articles.set_status(
                article, ArticleStatus.QUEUED, now, f"{action.value} by {admin_id}"
            )
            await repos.deliveries.open(article, self._languages, now, priority)
            if urgent:
                await repos.deliveries.prioritize(article.id, priority)
        await self._close_cards(repos, ctx, article.id, action.value, admin_id)
        await ctx.event(
            repos, "info", "review_decision", article=article.id, action=action.value, by=admin_id
        )
        await repos.commit()
        return OUTCOME_FA[action]

    @staticmethod
    async def _withdraw(repos: Repositories, article: Article) -> bool:
        return article.status != ArticleStatus.QUEUED.value or await repos.deliveries.withdraw(
            article.id
        )

    async def split(
        self, repos: Repositories, ctx: RunContext, article_id: int, admin_id: int
    ) -> str:
        """/split: an item that was put into the wrong story gets its own."""
        article = await repos.articles.get(article_id)
        if article is None:
            return "خبری با این شماره پیدا نشد."
        sent = await repos.deliveries.of(article_id)
        if article.status not in WAITING | {ArticleStatus.MERGED.value} or sent:
            return f"فقط خبر ادغام‌شده یا منتظر تصمیم جدا می‌شود (وضعیت: {article.status})."
        if self._too_old(article, ctx):
            return "این خبر قدیمی شده و دیگر منتشر نمی‌شود."
        if not await self._base.stories.split(repos, ctx, article):
            return "این خبر، خبر اصلی ماجراست یا در ماجرایی نیست."
        now = ctx.now()
        article.review_reason = SPLIT
        if article.base_text_id is None:  # merged before the AI saw it
            await repos.articles.set_status(article, ArticleStatus.AI_PENDING, now, SPLIT)
            await repos.jobs.enqueue(article.id, Stage.AI, now, SPLIT_PRIORITY, reset=True)
            answer = "🧩 جدا شد؛ حالا متن خودش ساخته می‌شود."
        else:
            await self._rescore_human(repos, article)
            await repos.articles.set_status(article, ArticleStatus.PENDING_REVIEW, now, SPLIT)
            await self._close_cards(repos, ctx, article.id, SPLIT, admin_id)
            answer = "🧩 جدا شد؛ کارت خودش را می‌فرستم."
        await ctx.event(repos, "info", "admin_split", article=article.id, by=admin_id)
        await repos.commit()
        return answer

    async def _rescore_human(self, repos: Repositories, article: Article) -> None:
        story = await repos.stories.get(article.story_id)
        score = lead_confidence(self._cfg, article, story, "human")
        article.confidence_score = score.value
        article.scores = {**(article.scores or {}), "confidence": score.as_dict()}

    async def _ask_for_edit(
        self, repos: Repositories, ctx: RunContext, article: Article, admin_id: int
    ) -> str:
        if not await self._withdraw(repos, article):
            await repos.rollback()
            return "دست‌کم یک زبان این خبر را فرستاده است؛ ویرایش دیگر به همه نمی‌رسد."
        if article.status == ArticleStatus.QUEUED.value:  # out of every queue until approved again
            article.review_reason = "being_edited"
            await repos.releases.forget(article.id)
            await repos.articles.set_status(
                article, ArticleStatus.PENDING_REVIEW, ctx.now(), "being_edited"
            )
        base = await repos.texts.base(article.base_text_id)
        current = f"{base.title}\n\n{base.summary}" if base else article.title_original
        text = (
            f"✏️ <b>ویرایش خبر #{article.id}</b>\n"
            "متن تازه را <b>به انگلیسی</b> در پاسخ (Reply) به همین پیام بفرستید: خط اول عنوان، بعد "
            "متن خبر. همهٔ زبان‌ها دوباره از روی همین متن ترجمه می‌شوند.\n\n"
            f"<code>{esc(current[:3000])}</code>"
        )
        markup = {"force_reply": True, "input_field_placeholder": "English title, then text"}
        message_id = await self._send(ctx, admin_id, text, markup)
        if message_id is not None:
            await self._remember(repos, ctx, article.id, "edit_prompt", admin_id, message_id)
        await repos.commit()
        return "✏️ متن انگلیسی تازه را در پاسخ به پیامی که فرستادم بنویسید."

    # ---------------------------------------------------------------- updates
    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        if query.from_user.id not in ctx.admin_ids:
            return "ignored:not_admin"  # strangers get no answer
        parsed = parse_callback(query.data)
        answer = ""
        if parsed is not None:
            answer = await self.decide(repos, ctx, parsed[1], parsed[0], query.from_user.id)
        if ctx.bot is not None:
            # answered too late (the next run): Telegram refuses, the decision stands
            with contextlib.suppress(TelegramError):
                await ctx.bot.call(
                    "answerCallbackQuery", {"callback_query_id": query.id, "text": answer[:190]}
                )
        if len(answer) > 60:  # a refusal with an explanation must not get lost in a toast
            await self._send(ctx, query.from_user.id, esc(answer))
        return f"review:{parsed[0].value}" if parsed else "ignored:callback"

    async def on_edit_reply(
        self, repos: Repositories, ctx: RunContext, message: Message
    ) -> str | None:
        """None when the message is not a reply to one of our edit prompts."""
        reply = message.reply_to_message
        request = (
            await repos.reviews.edit_prompt(message.chat.id, reply.message_id) if reply else None
        )
        if request is None:
            return None
        article = await repos.articles.get(request.article_id)
        waiting = {ArticleStatus.PENDING_REVIEW.value, ArticleStatus.HELD.value}
        if article is None or article.status not in waiting:
            await repos.reviews.close(request, "closed", ctx.now(), message.chat.id)
            await repos.commit()
            await self._send(ctx, message.chat.id, "این خبر دیگر منتظر ویرایش نیست.")
            return "review:edit_too_late"
        problem = await self._save_edit(repos, ctx, article, message.body, message.chat.id)
        if problem:
            await self._send(ctx, message.chat.id, esc(problem))
            return "review:edit_invalid"
        await repos.commit()
        return "review:edited"

    async def _save_edit(
        self, repos: Repositories, ctx: RunContext, article: Article, text: str, admin_id: int
    ) -> str:
        """'' = saved as a new base text, else what is wrong with it (Persian)."""
        again = " دوباره در پاسخ به همان پیام بفرستید."
        parsed = parse_edit(text)
        if parsed is None:
            return "خط اول عنوان و حداقل یک خط متن لازم است." + again
        previous = await repos.texts.base(article.base_text_id)
        old = dict((previous.draft or {}) if previous else {})
        # the AI's quotes and claims no longer describe the text
        old.update(title=parsed[0], summary=parsed[1], quotes=[], claims=[], platforms=[])
        old["release"] = None
        draft = BaseDraft.model_validate(old).cleaned()
        limit = self._cfg.pipeline.ai.max_input_chars_per_article
        source = guard.Source(source_text(article, limit), self._rules[article.language])
        certainty = Certainty(article.certainty or Certainty.REPORT.value)
        # advisory for facts (a human wrote it and a human approves it): the card shows them
        report = self._base.check(draft, source, certainty)
        blocking = [i for i in report.issues if i.kind in BLOCKING]
        if any(i.kind == "not_english" for i in blocking):
            return (
                "متن مبنا باید انگلیسی باشد، چون همهٔ زبان‌ها (فارسی هم) از روی آن ترجمه می‌شوند."
                + again
            )
        if any(i.kind == "rumor_as_fact" for i in blocking):
            return (
                "این خبر شایعه است؛ در متن انگلیسی بنویسید که تأیید نشده (مثلاً reportedly یا "
                "rumor)." + again
            )
        if blocking:
            return f"{guard.describe(GuardReport(blocking))[0]}." + again
        platforms, release = self._facts(previous, draft)
        base = await repos.texts.add_base(
            BaseTextRow(
                article_id=article.id,
                origin="human",
                prompt_version="human",
                title=draft.title,
                summary=draft.summary,
                platforms=platforms,
                release=release,
                game=previous.game if previous else draft.game,
                names=self._base.kept_names(article, draft),
                draft=draft.model_dump(),
                guard=report.as_dict(),
                created_by=admin_id,
                created_at=ctx.now(),
            )
        )
        article.base_text_id = base.id
        article.certainty = certainty.value
        article.review_reason = "human_edit"
        await self._rescore_human(repos, article)
        await repos.articles.set_status(
            article, ArticleStatus.PENDING_REVIEW, ctx.now(), "human_edit"
        )
        await self._close_cards(repos, ctx, article.id, "edited", admin_id)
        return ""

    def _facts(
        self, previous: BaseTextRow | None, draft: BaseDraft
    ) -> tuple[list[str], dict[str, Any] | None]:
        """Platform and date lines stay, unless the new text says something else."""
        found = self._base.platforms.find(draft.text)
        platforms = list(previous.platforms or []) if previous else []
        if found and not set(found) & set(platforms):
            platforms = found
        release = previous.release if previous else None
        if release:
            english = self._rules["en"]
            months = english.months(draft.text)
            values = {v for q in english.quantities(draft.text) for v in q.values}
            years = {v for v in values if v.isdigit() and 1970 <= int(v) <= 2100}
            if (months and release.get("month") not in months) or (
                years and str(release.get("year")) not in years
            ):
                release = None
        return platforms, release
