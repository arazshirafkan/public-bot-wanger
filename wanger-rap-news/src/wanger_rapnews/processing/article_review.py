"""Human review of public-source articles (Phase 2): the same cards and decisions as channel
posts (``processing/review.py``), for the ``articles`` table. Callback data ``ar:a:<id>`` /
``ar:r:<id>``.

A card shows what would be published: the headline, the summary (or the source's own headline
in COPY), the excerpt, the status line and the link to the article. Approving an article whose
AI step did not run (no AI, a left-out or duplicate item an admin wants anyway) publishes the
source's headline, the excerpt and the link (COPY), never anything the bot made up.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc, link, safe_href
from wanger_rapnews.core.text import truncate
from wanger_rapnews.enums import ArticleStatus, JobKind, Mode, Verification
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.processing.articles import enqueue_article, enqueue_article_publish
from wanger_rapnews.publishing.compose import article_parts, article_site
from wanger_rapnews.sources.articles import excerpt
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

log = logging.getLogger("wanger_rapnews.article_review")

#: statuses an admin's /approve can publish (an item the bot left out included, like a post
#: the bot thought a duplicate)
APPROVABLE = (
    ArticleStatus.PENDING_REVIEW.value,
    ArticleStatus.IGNORED_DUPLICATE.value,
    ArticleStatus.IGNORED_IRRELEVANT.value,
)

BAD_ID = "شناسه معتبر نیست (۶ تا ۳۲ نویسهٔ هگز، مثل 1a2b3c4d)."
NOT_FOUND = "پست یا خبری با این شناسه پیدا نشد."
AMBIGUOUS = "چند پست یا خبر با این شروع هست؛ شناسهٔ بلندتری بفرستید."


def article_keyboard(article_id: uuid.UUID) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ تأیید", "callback_data": f"ar:a:{article_id.hex}"},
                {"text": "❌ رد", "callback_data": f"ar:r:{article_id.hex}"},
            ]
        ]
    }


async def resolve(repos: Repos, raw: str) -> TelegramPost | Article | str:
    """A channel post or an article by its full id or its first ≥ 6 hex digits (both tables:
    the admin commands take either). A prefix that fits both is ambiguous."""
    value = raw.strip().lower().replace("-", "")
    if not (6 <= len(value) <= 32) or any(c not in "0123456789abcdef" for c in value):
        return BAD_ID
    if len(value) == 32:
        key = uuid.UUID(value)
        return await repos.posts.get(key) or await repos.articles.get(key) or NOT_FOUND
    found: list[TelegramPost | Article] = [
        *await repos.posts.by_short_id(value),
        *await repos.articles.by_short_id(value),
    ]
    if not found:
        return NOT_FOUND
    if len(found) > 1:
        return AMBIGUOUS
    return found[0]


class ArticleReviewService:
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

    # ---------------------------------------------------------------- decisions
    async def approve(self, article_id: uuid.UUID, admin_id: int) -> str:
        now = self._clock.now()
        cfg = self._cfg.pipeline
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None:
                return NOT_FOUND
            sid = short_id(article.id)
            if article.status not in APPROVABLE:
                status = texts.STATUS_FA.get(article.status, article.status)
                return f"خبر <code>{sid}</code> منتظر تأیید نیست (وضعیت: {status})."
            forced = article.status != ArticleStatus.PENDING_REVIEW.value
            if not article.mode_used:
                article.mode_used = Mode.COPY.value
            if article.verification is None:
                article.verification = Verification.UNVERIFIED.value
            if article.processed_at is None or forced:
                # left out before the excerpt was chosen: the same rules now (D-18), for the
                # channel of its language (D-26)
                limit = (article.meta or {}).get("snippet_limit")
                article.excerpt = excerpt(
                    article.description,
                    title=article.title,
                    language=article.language,
                    destination_language=self._cfg.languages.code(article.scene),
                    paywalled=article.paywalled,
                    snippet_limit=int(limit) if isinstance(limit, int) else None,
                    cfg=cfg.articles,
                )
                article.processed_at = article.processed_at or now
            article.status = ArticleStatus.APPROVED.value
            article.status_reason = None
            review = dict(article.review or {})
            review.update({"decision": "approved", "by": admin_id, "at": now.isoformat()})
            article.review = review
            article.updated_at = now
            await enqueue_article_publish(repos, article.id, now, cfg.publish.max_attempts)
            await repos.logs.add(
                "approved_by_admin", now, article_id=article.id, by=admin_id,
                forced=forced or None,
            )  # fmt: skip
        await self._wake.notify(WORK_TOPIC)
        return f"✅ خبر <code>{sid}</code> تأیید شد و در صف انتشار است."

    async def reject(self, article_id: uuid.UUID, admin_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None:
                return NOT_FOUND
            sid = short_id(article.id)
            if article.status != ArticleStatus.PENDING_REVIEW.value:
                status = texts.STATUS_FA.get(article.status, article.status)
                return f"خبر <code>{sid}</code> منتظر تأیید نیست (وضعیت: {status})."
            article.status = ArticleStatus.REJECTED.value
            review = dict(article.review or {})
            review.update({"decision": "rejected", "by": admin_id, "at": now.isoformat()})
            article.review = review
            article.status_reason = "rejected by an admin"
            article.updated_at = now
            await repos.jobs.cancel_for_article(article.id, JobKind.ARTICLE_PUBLISH.value, now)
            await repos.logs.add("rejected_by_admin", now, article_id=article.id, by=admin_id)
        return f"❌ خبر <code>{sid}</code> رد شد."

    async def retry(self, article_id: uuid.UUID, admin_id: int) -> str:
        """A FAILED article back in the queue: processed again when it failed before a
        decision (an AI outage), otherwise sent again — never an uncertain send."""
        now = self._clock.now()
        cfg = self._cfg.pipeline
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None:
                return NOT_FOUND
            sid = short_id(article.id)
            if article.status != ArticleStatus.FAILED.value:
                status = texts.STATUS_FA.get(article.status, article.status)
                return f"فقط خبر ناموفق دوباره فرستاده می‌شود (وضعیت <code>{sid}</code>: {status})."
            article.updated_at = now
            sends = 0
            if article.processed_at is None:
                article.status = ArticleStatus.RECEIVED.value
                article.status_reason = None
                await enqueue_article(repos, article.id, now, cfg.publish.max_attempts, again=True)
                reply = f"🔁 خبر <code>{sid}</code> دوباره پردازش می‌شود."
            else:
                article.status = ArticleStatus.APPROVED.value
                article.status_reason = None
                sends = await repos.published.reset_failed_article(article.id, now)
                await enqueue_article_publish(repos, article.id, now, cfg.publish.max_attempts)
                reply = f"🔁 خبر <code>{sid}</code> دوباره در صف انتشار است."
            await repos.logs.add(
                "retry_by_admin", now, article_id=article.id, by=admin_id, sends=sends
            )
        await self._wake.notify(WORK_TOPIC)
        return reply

    # ---------------------------------------------------------------- cards
    def card(self, article: Article) -> str:
        sid = short_id(article.id)
        pack = self._cfg.languages.pack(article.scene)
        headline, summary, status = article_parts(article, pack)
        anchor = f" · {link(article.url, 'لینک خبر')}" if safe_href(article.url) else ""
        reasons = (article.review or {}).get("reasons") or []
        reason_text = " · ".join(texts.reason_fa(r, self._labels) for r in reasons)
        mode = article.mode_used or (article.review or {}).get("mode_requested") or "copy"
        preview_len = self._cfg.pipeline.review.preview_chars
        body = summary or article.description or ""
        lines = [
            f"<b>🕵️ خبر منتظر تأیید</b> — <code>{sid}</code>",
            f"منبع: {esc(article_site(article))}{anchor}",
            f"کانال: {esc(self._cfg.languages.describe(article.scene))}",
            f"حالت انتشار: {esc(texts.MODE_FA.get(mode, mode))} · 📌 {esc(status)}",
            f"دلیل: {esc(reason_text or '-')}",
        ]
        semi = texts.semi_line(article.review, self._cfg.languages.pack(None).timezone)
        if semi:  # Phase 5 (D-42)
            lines.append(semi)
        lines += [
            "",
            f"🎤 <b>{esc(headline)}</b>",
        ]
        if body.strip():
            lines += ["", esc(truncate(body.strip(), preview_len))]
        if article.excerpt:
            lines += ["", f"📝 {esc(truncate(article.excerpt, 300))}"]
        lines += ["", f"/approve {sid} · /reject {sid}"]
        return "\n".join(lines)

    async def send_cards(self) -> int:
        if not self._cfg.pipeline.review.notify_admins:
            return 0
        async with self._db.tx() as repos:
            articles = await repos.articles.needing_cards(
                self._cfg.pipeline.review.max_cards_per_cycle
            )
            work = [(a.id, self.card(a)) for a in articles]
        total = 0
        for article_id, text in work:
            sent = await self._notifier.send(
                text, everyone=True, keyboard=article_keyboard(article_id)
            )
            total += len(sent)
            async with self._db.tx() as repos:
                article = await repos.articles.get(article_id)
                if article is None or article.status != ArticleStatus.PENDING_REVIEW.value:
                    continue
                review = dict(article.review or {})
                review["cards"] = [list(pair) for pair in sent]
                article.review = review
                await repos.logs.add(
                    "review_card_sent", self._clock.now(), article_id=article_id,
                    admins=len(sent),
                )  # fmt: skip
        return total

    # ---------------------------------------------------------------- Phase 5: semi-automatic
    async def approve_due(self) -> int:
        """A semi-automatic article nobody rejected goes out at its moment (D-42): the same
        path as an admin's ✅, by ``auto``."""
        cfg = self._cfg.pipeline
        now = self._clock.now()
        async with self._db.tx() as repos:
            due = await repos.articles.due_auto_approve(now, cfg.review.semi_per_cycle)
        approved: list[str] = []
        for article_id in due:
            async with self._db.tx() as repos:
                article = await repos.articles.get_for_update(article_id)
                if (
                    article is None
                    or article.status != ArticleStatus.PENDING_REVIEW.value
                    or article.auto_approve_at is None
                    or article.auto_approve_at > now
                ):
                    continue
                review = dict(article.review or {})
                article.auto_approve_at = None
                if review.get("decision") or review.get("level") != "semi":
                    continue
                if not article.mode_used:
                    article.mode_used = Mode.COPY.value
                if article.verification is None:
                    article.verification = Verification.UNVERIFIED.value
                article.status = ArticleStatus.APPROVED.value
                article.status_reason = None
                review.update({"decision": "approved", "by": "auto", "at": now.isoformat()})
                article.review = review
                article.updated_at = now
                await enqueue_article_publish(repos, article.id, now, cfg.publish.max_attempts)
                await repos.logs.add("approved_semi_auto", now, article_id=article.id)
                approved.append(short_id(article.id))
        if approved:
            await self._wake.notify(WORK_TOPIC)
            ids = " ".join(f"<code>{sid}</code>" for sid in approved)
            await self._notifier.send(
                f"⏳ نیمه‌خودکار: مهلت بازبینی تمام شد و کسی رد نکرد؛ منتشر می‌شود: {ids}\n"
                "اگر لازم شد: /correct &lt;id&gt; delete"
            )
        return len(approved)

    async def pending_lines(self, limit: int) -> tuple[int, list[str]]:
        """(how many articles wait, one line each for /pending)."""
        async with self._db.tx() as repos:
            articles = await repos.articles.by_status(ArticleStatus.PENDING_REVIEW, limit)
            total = await repos.articles.count_status(ArticleStatus.PENDING_REVIEW)
        lines = []
        for article in articles:
            reasons = (article.review or {}).get("reasons") or []
            reason = texts.reason_fa(reasons[0], self._labels) if reasons else "-"
            headline, _, _ = article_parts(article)
            lines.append(
                f"• 📰 <code>{short_id(article.id)}</code> {esc(truncate(headline, 80))}\n"
                f"  ↳ {esc(reason)}"
            )
        return total, lines
