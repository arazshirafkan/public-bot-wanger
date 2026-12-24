"""Routed channels (Phase 6, docs/DECISIONS.md D-47, D-48): copies of news already published in
a main channel, chosen by each routed channel's rule — the ``routes`` step of the scheduler.

Each tick:

1. **withdraw** — copies of withdrawn news (/correct … delete) go too: deleted within 48 hours
   of their own sending, after that a withdrawal note in the channel's language;
2. **match** — published items a route takes become ``route_copies`` rows (one per item and
   channel), only for news published since the rule was set and in ``routing.window_hours``;
3. **send** — a same-language copy is the main channel's text with the routed channel's own CTA
   (the same planner: an album stays one album). A translated copy is an AI text in the
   channel's language, post-checked, and it waits for an admin's ✅ when D-48 asks for one.
   Never the source's text in another language (no AI → it waits, then is skipped);
4. **sync** — a sent copy follows its news for ``routing.sync_hours``: when the main messages
   change (an edit, «📌», «🚨», an admin's correction, a correction message) it is rebuilt and
   edited in place; a translated copy whose news' text changed is translated again (and
   reviewed again when D-48 asks); an admin's note under the news is repeated under a
   same-language copy, and translated for a translated copy (D-53: a translation only,
   post-checked, the admins' ✅ first when D-48 asks; ``rn:a|r:<copy>.<note>``).

Nothing is touched while the news waits for a human (a pending edit), and every message goes
through claim → send → record (golden rule 6).
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.ai.service import AIService
from wanger_rapnews.ai.terminology import TerminologyService
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import truncate
from wanger_rapnews.destinations import destination_of_chat
from wanger_rapnews.enums import (
    ArticleStatus,
    CopyStatus,
    Mode,
    PostStatus,
    SendKind,
    SendStatus,
)
from wanger_rapnews.ports import BotApi, Clock
from wanger_rapnews.processing.articles import article_text
from wanger_rapnews.processing.classify import Classification
from wanger_rapnews.processing.routes import (
    Rule,
    copy_review_reasons,
    digest,
    item_categories,
    match,
)
from wanger_rapnews.processing.transform import (
    AI_BLOCKED,
    AI_BUDGET,
    AI_FAILED,
    AI_UNAVAILABLE,
    Transformed,
    Transformer,
)
from wanger_rapnews.publishing.compose import (
    admin_correction,
    article_plan_input,
    article_site,
    load_context,
    plan_input,
    post_footer,
    shows_breaking,
    status_icons,
    status_label,
)
from wanger_rapnews.publishing.edits import NOT_MODIFIED, EditService, post_text
from wanger_rapnews.publishing.fit import truncate_html, visible_len
from wanger_rapnews.publishing.planner import Plan, PlanInput, build_plan
from wanger_rapnews.publishing.publisher import PAUSED_KEY, Executed, PublishService
from wanger_rapnews.publishing.render import Renderer, plain_to_html
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import (
    Article,
    Channel,
    PublishedPost,
    Route,
    RouteCopy,
    Summary,
    TelegramPost,
    Translation,
)
from wanger_rapnews.storage.repositories import Repos, short_id
from wanger_rapnews.storage.repositories_routing import item_key
from wanger_rapnews.workers.errors import Deferred

log = logging.getLogger(__name__)

#: why no AI text came back: try again later (never the source's text in another language)
AI_REASONS = frozenset({AI_BUDGET, AI_FAILED, AI_UNAVAILABLE, AI_BLOCKED})
#: the main messages whose text a copy follows: the news itself and the correction messages
#: under it (an admin's note, a source edit's correction, an edit's fallback)
FOLLOWED_PREFIXES = ("note:", "correction:")
#: an admin's note is repeated under a same-language copy (a correction message is not: the
#: copy is rebuilt from the news' current text instead)
NOTE_PREFIX = "note:"
#: D-53: a translated note's state per copy and note (settings: ``route.note.<copy>.<note>``):
#: ``retry`` (the AI failed; ``attempts``), ``review`` (waits for an admin), ``ready`` /
#: ``approved`` (goes out), ``rejected``, ``failed`` (given up) — the message itself is the
#: ``routenote:<copy>:<note>`` send, as for a same-language copy
NOTE_STATE_PREFIX = "route.note."
#: an AI that is off, unavailable or out of budget: the note waits (nothing is counted)
NOTE_WAIT_REASONS = frozenset({AI_BUDGET, AI_UNAVAILABLE})
#: the note card's parts (visible characters): with its header, within one Telegram message
NOTE_CARD_TEXT_CHARS = 3000
NOTE_CARD_ORIGINAL_CHARS = 400
REVIEW_REASONS_FA = {
    "sensitive": "خبر حساس",
    "sensitive_category": "دستهٔ حساس",
    "reviewed_news": "خودِ خبر بازبینی انسانی داشت",
    "summary_too_long": "متن بلندتر از سقف",
}


def copy_key(chat_id: int, ref: str) -> str:
    """The send key of a copy's messages (``:<index>`` is added per message)."""
    return f"route:{chat_id}:{ref}"


def copy_keyboard(copy_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ انتشار ترجمه", "callback_data": f"rc:a:{copy_id}"},
                {"text": "❌ رد", "callback_data": f"rc:r:{copy_id}"},
            ]
        ]
    }


def note_state_key(copy_id: int, note_id: int) -> str:
    return f"{NOTE_STATE_PREFIX}{copy_id}.{note_id}"


def note_keyboard(copy_id: int, note_id: int) -> dict[str, Any]:
    ref = f"{copy_id}.{note_id}"
    return {
        "inline_keyboard": [
            [
                {"text": "✅ انتشار ترجمهٔ یادداشت", "callback_data": f"rn:a:{ref}"},
                {"text": "❌ رد", "callback_data": f"rn:r:{ref}"},
            ]
        ]
    }


def reason_text(reason: str) -> str:
    if reason.startswith("postcheck:"):
        return f"بررسی متن: {reason.split(':', 1)[1]}"
    return REVIEW_REASONS_FA.get(reason, reason)


def rule_of(route: Route, language: str) -> Rule:
    return Rule(
        scenes=tuple(route.scenes or [language]),
        categories=tuple(route.categories) if route.categories else None,
        breaking=bool(route.breaking),
        min_importance=route.min_importance,
    )


def _ids(row: PublishedPost) -> list[int]:
    return [int(i) for i in row.destination_message_ids or []]


class RouteService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        renderer: Renderer,
        publisher: PublishService,
        api: BotApi | None,
        transformer: Transformer,
        ai: AIService,
        terms: TerminologyService,
        notifier: Notifier,
        clock: Clock,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._renderer = renderer
        self._publisher = publisher
        self._api = api
        self._transformer = transformer
        self._ai = ai
        self._terms = terms
        self._notifier = notifier
        self._clock = clock

    # ---------------------------------------------------------------- the scheduler step
    async def tick(self) -> dict[str, int] | str:
        if not self._cfg.pipeline.routing.enabled:
            return "off"
        if self._api is None:
            return "no_bot_token"
        counts: Counter[str] = Counter()
        await self._withdraw_all(counts)  # even while paused: wrong news must go
        async with self._db.tx() as repos:
            paused = bool(await repos.settings.get(PAUSED_KEY, False))
        if paused:
            counts["paused"] += 1
            return dict(counts)
        await self._match(counts)
        await self._send_due(counts)
        await self._sync_all(counts)
        return dict(counts)

    # ---------------------------------------------------------------- 1. match
    async def _match(self, counts: Counter[str]) -> None:
        routing = self._cfg.pipeline.routing
        now = self._clock.now()
        window = now - timedelta(hours=routing.window_hours)
        defaults = self._cfg.pipeline.defaults.destination
        async with self._db.tx() as repos:
            for route, channel, row in await repos.routes.listing(active_only=True):
                settings = DestinationConfig.of(row, defaults)
                language = self._cfg.languages.code(settings.default_language)
                rule = rule_of(route, language)
                found = await repos.copies.candidates(
                    list(rule.scenes), max(route.since, window), routing.candidates_per_route
                )
                if not found:
                    continue
                posts = [c.post.id for c in found if c.post is not None]
                articles = [c.article.id for c in found if c.article is not None]
                have = await repos.copies.existing(channel.id, posts, articles)
                mains = await repos.copies.main_chats(posts, articles)
                for candidate in found:
                    main_chat = mains.get(candidate.key)
                    if candidate.key in have or main_chat is None:
                        continue  # copied already, or its main messages are not out yet
                    if main_chat == channel.chat_id:
                        continue  # this channel published it as its main channel
                    item = candidate.item
                    why = match(
                        rule,
                        scene=self._cfg.languages.code(item.scene),
                        categories=item_categories(item.classification),
                        breaking=shows_breaking(item, self._cfg),
                        importance=candidate.importance,
                    )
                    if why is None:
                        continue
                    translated = language != self._cfg.languages.code(item.scene)
                    added = await repos.copies.add(
                        {
                            "route_id": route.id,
                            "channel_id": channel.id,
                            "telegram_post_id": candidate.post.id if candidate.post else None,
                            "article_id": candidate.article.id if candidate.article else None,
                            "language": language,
                            "translated": translated,
                            "status": CopyStatus.PENDING.value,
                            "reason": why,
                            "attempts": 0,
                            "next_attempt_at": now,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
                    if added is None:
                        continue
                    counts["matched"] += 1
                    await repos.logs.add(
                        "route_matched",
                        now,
                        post_id=candidate.post.id if candidate.post else None,
                        article_id=candidate.article.id if candidate.article else None,
                        copy=added,
                        chat_id=channel.chat_id,
                        why=why,
                        translated=translated or None,
                    )

    # ---------------------------------------------------------------- 3. send
    async def _send_due(self, counts: Counter[str]) -> None:
        routing = self._cfg.pipeline.routing
        async with self._db.tx() as repos:
            due = await repos.copies.due(self._clock.now(), routing.per_tick)
        for copy_id in due:
            try:
                outcome = await self._make(copy_id)
            except Deferred as exc:  # a held claim, a long 429: later, no attempt used
                await self._later(copy_id, exc.delay)
                outcome = "deferred"
            except Exception:  # one broken copy never stops the others (it runs out of tries)
                log.exception("route_copy_failed", extra={"copy": copy_id})
                outcome = await self._retry(copy_id, "error")
            counts[outcome.split(":")[0]] += 1

    async def _make(self, copy_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            if copy is None or copy.status != CopyStatus.PENDING.value:
                return "skip"
            item = await self._item(repos, copy)
            route = await repos.routes.get(copy.route_id)
            channel = await repos.channels.get(copy.channel_id)
            if item is None or channel is None:
                return self._final(copy, CopyStatus.SKIPPED, "missing")
            if item.withdrawn_at is not None:
                return self._final(copy, CopyStatus.SKIPPED, "withdrawn")
            if (route is None or not route.active) and copy.sent_at is None:
                return self._final(copy, CopyStatus.SKIPPED, "route_off")
            if not settled(item):  # an edit waits for a human: nothing is copied meanwhile
                copy.next_attempt_at = now + timedelta(
                    minutes=self._cfg.pipeline.routing.retry_minutes
                )
                copy.updated_at = now
                return "waiting"
            translated = copy.translated
        if translated:
            return await self._make_translated(copy_id)
        return await self._send_same(copy_id)

    async def _send_same(self, copy_id: int) -> str:
        async with self._db.tx() as repos:
            copy, item, channel = await self._load(repos, copy_id)
            plan_in = await self._target(repos, copy, item, channel)
            if plan_in is None:
                return self._final(copy, CopyStatus.SKIPPED, "no_destination")
            plan = build_plan(plan_in, self._cfg.pipeline.publish)
            if not plan.ops:
                return self._final(copy, CopyStatus.SKIPPED, "nothing_to_publish")
            main_key = await self._main_key(repos, copy)
            send = self._send_args(copy, item, channel)
        done = await self._publisher.send_plan(plan, **send)
        return await self._sent(copy_id, done, main_key=main_key, text=None)

    # ---------------------------------------------------------------- 3b. translated copies
    async def _make_translated(self, copy_id: int) -> str:
        async with self._db.tx() as repos:
            copy, item, _ = await self._load(repos, copy_id)
            source, source_language = self.source_of(item)
            key = digest(source)
            draft = dict(copy.draft or {})
            language = copy.language
            post_id = copy.telegram_post_id
            article_id = copy.article_id
        fresh = draft.get("content_key") == key and bool(draft.get("text"))
        if not fresh:
            made = await self._translate(
                copy_id, post_id, article_id, source, source_language, language, key
            )
            if isinstance(made, str):
                return made
            draft = made
        if draft.get("review") and draft.get("approved_by") is None:
            return await self._ask_review(copy_id, draft)
        return await self._apply_translation(copy_id, draft)

    def source_of(self, item: TelegramPost | Article) -> tuple[str, str | None]:
        """What a translation is made from: the admin's corrected text when there is one (it
        is the news now), otherwise the source's own text — never an earlier AI text."""
        scene = self._cfg.languages.code(item.scene)
        corrected = admin_correction(item)
        if corrected is not None:
            headline, text = corrected
            return "\n\n".join(p for p in (headline, text) if p), scene
        if isinstance(item, TelegramPost):
            detected = (item.classification or {}).get("language")
            return post_text(item), str(detected) if detected else None
        return article_text(item), self._cfg.languages.code(item.language or item.scene)

    async def _translate(
        self,
        copy_id: int,
        post_id: uuid.UUID | None,
        article_id: uuid.UUID | None,
        source: str,
        source_language: str | None,
        language: str,
        key: str,
    ) -> dict[str, Any] | str:
        why = await self._ai.usable()
        if why is not None:
            return await self._retry(copy_id, f"ai_{why}")
        result = await self._transformer.run(
            post_id=post_id,
            article_id=article_id,
            mode=Mode.SMART,
            text=source,
            classification=Classification(language=source_language),
            glossary=await self._terms.glossary_for(source, language),
            language=language,
            analyse=False,
        )
        missing = sorted(AI_REASONS & set(result.review_reasons))
        if missing or not result.text:
            return await self._retry(copy_id, missing[0] if missing else "ai_empty")
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy, item, _ = await self._load(repos, copy_id)
            await self._audit(repos, result, language, post_id, article_id)
            reasons = copy_review_reasons(
                item.classification,
                item.review,
                [r for r in result.review_reasons if r not in AI_REASONS],
            )
            draft: dict[str, Any] = {
                "headline": result.headline,
                "text": result.text,
                "translated_quotes": (result.ai_output or {}).get("translated_quotes", 0),
                "postcheck": list(result.postcheck),
                "steps": (result.ai_output or {}).get("steps"),
                "content_key": key,
                "made_at": now.isoformat(),
            }
            if reasons:
                draft["review"] = reasons
            copy.draft = draft
            copy.updated_at = now
            await repos.logs.add(
                "route_translated",
                now,
                post_id=post_id,
                article_id=article_id,
                copy=copy_id,
                language=language,
                review=reasons or None,
            )
        return draft

    async def _ask_review(self, copy_id: int, draft: dict[str, Any]) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy, item, channel = await self._load(repos, copy_id)
            copy.status = CopyStatus.REVIEW.value
            copy.draft = {**draft, "asked_at": now.isoformat()}
            copy.updated_at = now
            update = copy.sent_at is not None
            pack = self._cfg.languages.pack(copy.language)
            status = status_label(item.verification, pack, icons=status_icons(self._cfg))
            label = channel_label(channel)
            sid = short_id(item.id)
            await repos.logs.add(
                "route_review",
                now,
                post_id=copy.telegram_post_id,
                article_id=copy.article_id,
                copy=copy_id,
                reasons=draft.get("review"),
            )
        title = "به‌روزرسانی ترجمه" if update else "نسخهٔ ترجمه‌شده"
        reasons = "، ".join(esc(reason_text(r)) for r in draft.get("review") or [])
        headline = str(draft.get("headline") or "")
        card = (
            f"🌐 {title} برای {esc(label)} ({esc(self._cfg.languages.describe(copy.language))}) "
            f"— خبر <code>{sid}</code>\nدلیل بازبینی: {reasons}\n— — —\n"
            + (f"🎤 <b>{esc(headline)}</b>\n" if headline else "")
            + f"{esc(str(draft.get('text') or ''))}\n📌 {esc(status)}"
        )
        if visible_len(card) > 3900:  # what Telegram counts; tags and entities stay whole
            card = truncate_html(card, 3890)
        await self._notifier.send(card, everyone=True, keyboard=copy_keyboard(copy_id))
        return "review"

    async def decide(self, action: str, raw_id: str, admin_id: int) -> str:
        """An admin's ✅ / ❌ on a translated copy's card (``rc:a|r:<id>``)."""
        if not raw_id.isdigit():
            return "این دکمه دیگر معتبر نیست."
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(int(raw_id))
            if copy is None:
                return "❌ این نسخه پیدا نشد."
            if copy.status != CopyStatus.REVIEW.value:
                return f"ℹ️ این نسخه دیگر منتظر تصمیم نیست ({esc(copy.status)})."
            draft = dict(copy.draft or {})
            copy.decided_by = admin_id
            copy.updated_at = now
            if action == "a":
                draft["approved_by"] = admin_id
                copy.draft = draft
                copy.status = CopyStatus.PENDING.value
                copy.next_attempt_at = now
                event, reply = (
                    "route_approved",
                    ("✅ ترجمه تأیید شد؛ در دور بعدیِ زمان‌بند به کانال مسیر می‌رود."),
                )
            elif copy.sent_at is None:
                copy.status = CopyStatus.REJECTED.value
                copy.reason = "rejected_by_admin"
                event, reply = "route_rejected", "❌ رد شد؛ این خبر به آن کانال نمی‌رود."
            else:  # an update of a sent copy: the channel keeps the text it shows
                draft["rejected"] = admin_id
                copy.draft = draft
                copy.status = CopyStatus.SENT.value
                event, reply = "route_rejected", "❌ رد شد؛ متن قبلی در کانال مسیر می‌ماند."
            await repos.logs.add(
                event,
                now,
                post_id=copy.telegram_post_id,
                article_id=copy.article_id,
                copy=copy.id,
                by=admin_id,
            )
        return reply

    async def _apply_translation(self, copy_id: int, draft: dict[str, Any]) -> str:
        async with self._db.tx() as repos:
            copy, item, channel = await self._load(repos, copy_id)
            rows = await self._copy_rows(repos, copy, channel)
            text_only = any((r.details or {}).get("part") == "fallback" for r in rows)
            plan_in = await self._target(
                repos, copy, item, channel, draft=draft, text_only=text_only
            )
            if plan_in is None:
                return self._final(copy, CopyStatus.SKIPPED, "no_destination")
            plan = build_plan(plan_in, self._cfg.pipeline.publish)
            if not plan.ops:
                return self._final(copy, CopyStatus.SKIPPED, "nothing_to_publish")
            main_key = await self._main_key(repos, copy)
            send = self._send_args(copy, item, channel)
        shown = {k: draft.get(k) for k in ("headline", "text", "translated_quotes", "postcheck")}
        shown["content_key"] = draft.get("content_key")
        if not rows:
            done = await self._publisher.send_plan(plan, **send)
            return await self._sent(copy_id, done, main_key=main_key, text=shown)
        outcome = await self._edit_rows(copy_id, send, rows, plan)
        now = self._clock.now()
        async with self._db.tx() as repos:
            updated = await repos.copies.get_for_update(copy_id)
            assert updated is not None
            copy = updated
            copy.status = CopyStatus.SENT.value
            copy.updated_at = now
            copy.main_key = main_key
            if outcome.startswith("edited") or outcome == "same":
                copy.text, copy.draft = shown, None
            else:  # the channel keeps the earlier text; never retried for this text
                copy.draft = {"content_key": draft.get("content_key"), "failed": outcome}
            await repos.logs.add(
                "route_updated" if copy.draft is None else "route_update_failed",
                now,
                post_id=copy.telegram_post_id,
                article_id=copy.article_id,
                copy=copy_id,
                outcome=outcome,
            )
        if not (outcome.startswith("edited") or outcome == "same"):
            await self._tell(copy_id, f"ترجمهٔ تازه جای متن قبلی ننشست ({esc(outcome)})")
        return "updated" if outcome.startswith("edited") or outcome == "same" else outcome

    async def _audit(
        self,
        repos: Repos,
        result: Transformed,
        language: str,
        post_id: uuid.UUID | None,
        article_id: uuid.UUID | None,
    ) -> None:
        """Every AI text with its model and prompt version (spec §6, D-24)."""
        now = self._clock.now()
        provider = self._ai.provider.name
        for operation, call in result.calls:
            output = call.output
            if operation == "translate":
                await repos.ai_texts.add_translation(
                    Translation(
                        telegram_post_id=post_id,
                        article_id=article_id,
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
                        telegram_post_id=post_id,
                        article_id=article_id,
                        kind=operation,
                        language=language,
                        headline=str(getattr(output, "headline", ""))[:300],
                        text=str(body),
                        postcheck={"problems": result.postcheck, "route": True},
                        provider=provider,
                        model=call.model,
                        prompt_version=call.prompt_version,
                        created_at=now,
                    )
                )

    # ---------------------------------------------------------------- 1. withdraw
    async def _withdraw_all(self, counts: Counter[str]) -> None:
        async with self._db.tx() as repos:
            ids = await repos.copies.to_withdraw(self._cfg.pipeline.routing.sync_per_tick)
        for copy_id in ids:
            try:
                outcome = await self._withdraw(copy_id)
            except Deferred:
                outcome = "deferred"
            except Exception:
                log.exception("route_withdraw_failed", extra={"copy": copy_id})
                outcome = "error"
            counts[f"withdraw_{outcome}"] += 1

    async def _withdraw(self, copy_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            if copy is None:
                return "none"
            if copy.status in (CopyStatus.PENDING.value, CopyStatus.REVIEW.value):
                return self._final(copy, CopyStatus.SKIPPED, "withdrawn")
            if copy.status != CopyStatus.SENT.value:
                return "none"
            item = await self._item(repos, copy)
            channel = await repos.channels.get(copy.channel_id)
            if item is None or channel is None:
                return self._final(copy, CopyStatus.WITHDRAWN, "withdrawn")
            rows = await self._copy_rows(repos, copy, channel)
            message_ids = [i for r in rows for i in _ids(r)]
            reply_to = message_ids[0] if message_ids else None
            footer = await self._footer(repos, item, channel)
            chat_id, language, sent_at = channel.chat_id, copy.language, copy.sent_at
            post_id, article_id = copy.telegram_post_id, copy.article_id
        hours = self._cfg.pipeline.corrections.delete_max_hours
        error: str | None = None
        if message_ids and sent_at is not None and now - sent_at <= timedelta(hours=hours):
            assert self._api is not None
            try:
                await self._api.call(
                    "deleteMessages", {"chat_id": chat_id, "message_ids": message_ids[:100]}
                )
            except TelegramError as exc:
                error = exc.description
            else:
                return await self._withdrawn(copy_id, {"deleted": message_ids}, None)
        else:
            error = "older_than_48h" if message_ids else "no_messages"
        pack = self._cfg.languages.pack(language)
        body = self._renderer.body(
            body_html=plain_to_html(pack.withdrawn or "⛔️"), correction=True, language=language
        )
        note = f"{body}\n\n{footer}" if footer else body
        done = await self._publisher.send_note(
            key=f"routeoff:{copy_id}",
            chat_id=chat_id,
            reply_to=reply_to,
            text_html=note,
            post_id=post_id,
            article_id=article_id,
        )
        if done.status == "failed":
            outcome = await self._retry(copy_id, f"withdraw:{done.error or error}", keep=True)
            if outcome == "failed":  # out of tries: recorded as withdrawn, the admins told
                await self._withdrawn(copy_id, {"note_status": done.status}, done.error)
                await self._tell(copy_id, "نسخهٔ خبرِ پس‌گرفته از کانال مسیر پاک نشد")
            return "failed"
        return await self._withdrawn(copy_id, {"deleted": [], "note": done.message_ids}, error)

    async def _withdrawn(self, copy_id: int, result: dict[str, Any], error: str | None) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            assert copy is not None
            copy.status = CopyStatus.WITHDRAWN.value
            copy.withdrawn_at = now
            copy.updated_at = now
            copy.error = error
            await repos.logs.add(
                "route_withdrawn",
                now,
                post_id=copy.telegram_post_id,
                article_id=copy.article_id,
                copy=copy_id,
                **result,
            )
        return "deleted" if result.get("deleted") else "note"

    # ---------------------------------------------------------------- 4. sync
    async def _sync_all(self, counts: Counter[str]) -> None:
        routing = self._cfg.pipeline.routing
        since = self._clock.now() - timedelta(hours=routing.sync_hours)
        async with self._db.tx() as repos:
            ids = await repos.copies.sent_since(since, routing.sync_per_tick)
        for copy_id in ids:
            try:
                outcome = await self._sync(copy_id)
            except Deferred:
                outcome = "deferred"
            except Exception:
                log.exception("route_sync_failed", extra={"copy": copy_id})
                outcome = "error"
            if outcome != "same":
                counts[f"sync_{outcome.split(':')[0]}"] += 1

    async def _sync(self, copy_id: int) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get(copy_id)
            if copy is None or copy.status != CopyStatus.SENT.value:
                return "same"
            item = await self._item(repos, copy)
            channel = await repos.channels.get(copy.channel_id)
            if item is None or channel is None or item.withdrawn_at is not None:
                return "same"  # a withdrawal is the withdraw step's
            if not settled(item):
                return "same"  # an edit waits for a human: the copy waits too
            main_key = await self._main_key(repos, copy)
            rows = await self._copy_rows(repos, copy, channel)
            notes = [] if copy.translated else await self._main_notes(repos, copy)
            # D-53: the admins' notes, translated, under a translated copy
            translated_notes = (
                [
                    (note.id, text)
                    for note in await self._main_notes(repos, copy)
                    if (text := await self._note_text(repos, note)) is not None
                ]
                if copy.translated
                else []
            )
            first_id = next((i for r in rows for i in _ids(r)), None)
            send = self._send_args(copy, item, channel)
            translated = copy.translated
            shown = dict(copy.text or {})
            draft = dict(copy.draft or {})
            key = digest(self.source_of(item)[0]) if translated else None
            changed = main_key != copy.main_key
        for note in notes:  # an admin's note under the news: the same note under the copy
            await self._publisher.send_note(
                key=f"routenote:{copy_id}:{note.id}",
                chat_id=send["chat_id"],
                reply_to=first_id,
                text_html=note.text or "",
                post_id=send["post_id"],
                article_id=send["article_id"],
            )
        for note_id, note_text in translated_notes:
            try:
                await self._translated_note(copy_id, note_id, note_text, first_id)
            except Deferred:
                raise  # a held send claim: the whole sync waits, as for a same-language note
            except Exception:
                log.exception("route_note_failed", extra={"copy": copy_id, "note": note_id})
        if translated and key != shown.get("content_key"):
            settled_before = draft.get("content_key") == key and (
                draft.get("failed") or draft.get("rejected")
            )
            if not settled_before:  # the news' text changed: translate it again
                async with self._db.tx() as repos:
                    copy = await repos.copies.get_for_update(copy_id)
                    assert copy is not None
                    copy.status = CopyStatus.PENDING.value
                    copy.attempts = 0
                    copy.next_attempt_at = now
                    copy.reason = "content_changed"
                    copy.updated_at = now
                return "retranslate"
        if not changed:
            return "same"
        async with self._db.tx() as repos:
            copy, item, channel = await self._load(repos, copy_id)
            text_only = any((r.details or {}).get("part") == "fallback" for r in rows)
            plan_in = await self._target(
                repos, copy, item, channel, draft=shown if translated else None, text_only=text_only
            )
            plan = build_plan(plan_in, self._cfg.pipeline.publish) if plan_in else None
        outcome = "missing" if plan is None else await self._edit_rows(copy_id, send, rows, plan)
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            assert copy is not None
            copy.main_key = main_key  # never retried for this state of the news
            copy.updated_at = self._clock.now()
            if outcome not in ("same",) and not outcome.startswith("edited"):
                await repos.logs.add(
                    "route_sync_failed",
                    self._clock.now(),
                    level="warning",
                    post_id=copy.telegram_post_id,
                    article_id=copy.article_id,
                    copy=copy_id,
                    outcome=outcome,
                )
        if outcome not in ("same",) and not outcome.startswith("edited"):
            await self._tell(copy_id, f"تغییرِ خبر در نسخهٔ کانال مسیر اعمال نشد ({esc(outcome)})")
        return outcome

    # ---------------------------------------------------------------- D-53: translated notes
    async def _note_text(self, repos: Repos, note: PublishedPost) -> str | None:
        """The admin's own words of a note under the news (``note:<correction id>:0``)."""
        raw = note.idempotency_key.removeprefix(NOTE_PREFIX).split(":")[0]
        if not raw.isdigit():
            return None
        correction = await repos.corrections.get(int(raw))
        text = (correction.text or "").strip() if correction is not None else ""
        return text or None

    async def _translated_note(
        self, copy_id: int, note_id: int, text: str, reply_to: int | None
    ) -> str:
        """An admin's note under a translated copy: its own words translated into the
        channel's language (a translation only, post-checked, with the channel's quote mark),
        with the copy's attribution; an admin's ✅ first when D-48 asks for one. Once per copy
        and note."""
        key = f"routenote:{copy_id}:{note_id}"
        state_key = note_state_key(copy_id, note_id)
        async with self._db.tx() as repos:
            if await repos.published.get(f"{key}:0") is not None:  # its one message
                return "same"  # sent, or being sent: never twice
            state = dict(await repos.settings.get(state_key, None) or {})
            if state.get("status") in ("review", "rejected", "failed"):
                return "same"
            retry_at = state.get("next_at") if state.get("status") == "retry" else None
            if retry_at and self._clock.now() < datetime.fromisoformat(str(retry_at)):
                return "same"  # the AI failed: tried again routing.retry_minutes later
            copy, item, channel = await self._load(repos, copy_id)
            send = self._send_args(copy, item, channel)
            footer = await self._footer(repos, item, channel)
            language = copy.language
            source_language = self._cfg.languages.code(item.scene)
            classification, review = item.classification, item.review
        if footer is None:
            return "missing"
        if state.get("status") not in ("ready", "approved"):
            state = await self._translate_note(
                copy_id, note_id, text, source_language, language, send, state,
                (classification, review),
            )  # fmt: skip
            if state.get("status") not in ("ready", "approved"):
                return f"note_{state.get('status') or 'waiting'}"
        body_html = plain_to_html(str(state.get("text") or ""))
        body = self._renderer.body(body_html=body_html, correction=True, language=language)
        note_html = f"{body}\n\n{footer}"
        if visible_len(note_html) > self._cfg.pipeline.publish.text_limit:
            failed = {**state, "status": "failed", "reason": "too_long"}
            async with self._db.tx() as repos:
                await repos.settings.set(state_key, failed, self._clock.now())
            await self._tell(copy_id, "ترجمهٔ یادداشت ادمین از سقف پیام تلگرام بلندتر شد و نرفت")
            return "note_too_long"
        done = await self._publisher.send_note(
            key=key,
            chat_id=send["chat_id"],
            reply_to=reply_to,
            text_html=note_html,
            post_id=send["post_id"],
            article_id=send["article_id"],
        )
        return f"note:{done.status}"

    async def _translate_note(
        self,
        copy_id: int,
        note_id: int,
        text: str,
        source_language: str | None,
        language: str,
        send: dict[str, Any],
        state: dict[str, Any],
        news: tuple[Any, Any],
    ) -> dict[str, Any]:
        """The note's translation and what it waits for (``state`` as stored)."""
        if await self._ai.usable() is not None:
            return {**state, "status": "waiting"}  # nothing is stored: the next tick asks again
        post_id, article_id = send["post_id"], send["article_id"]
        result = await self._transformer.translate_text(
            post_id=post_id,
            article_id=article_id,
            text=text,
            source_language=source_language,
            language=language,
            glossary=await self._terms.glossary_for(text, language),
        )
        state_key = note_state_key(copy_id, note_id)
        now = self._clock.now()
        missing = sorted(AI_REASONS & set(result.review_reasons))
        if NOTE_WAIT_REASONS & set(missing):
            return {**state, "status": "waiting"}
        if missing or not result.text:
            routing = self._cfg.pipeline.routing
            attempts = int(state.get("attempts") or 0) + 1
            given_up = attempts >= routing.max_attempts
            state = {
                "status": "failed" if given_up else "retry",
                "attempts": attempts,
                "reason": missing[0] if missing else "ai_empty",
                "next_at": (now + timedelta(minutes=routing.retry_minutes)).isoformat(),
            }
            async with self._db.tx() as repos:
                await repos.settings.set(state_key, state, now)
            if given_up:
                await self._tell(copy_id, "یادداشت ادمین ترجمه نشد و زیر این نسخه نرفت")
            return state
        classification, review = news
        reasons = copy_review_reasons(
            classification, review, [r for r in result.review_reasons if r not in AI_REASONS]
        )
        state = {
            "status": "review" if reasons else "ready",
            "text": result.text,
            "postcheck": list(result.postcheck),
            "review": reasons or None,
            "translated_quotes": (result.ai_output or {}).get("translated_quotes", 0),
            "made_at": now.isoformat(),
        }
        async with self._db.tx() as repos:
            await self._audit(repos, result, language, post_id, article_id)
            await repos.settings.set(state_key, state, now)
            await repos.logs.add(
                "route_note_translated", now, post_id=post_id, article_id=article_id,
                copy=copy_id, note=note_id, review=reasons or None,
            )  # fmt: skip
        if reasons:
            await self._ask_note_review(copy_id, note_id, text, state)
        return state

    async def _ask_note_review(
        self, copy_id: int, note_id: int, original: str, state: dict[str, Any]
    ) -> None:
        async with self._db.tx() as repos:
            copy, item, channel = await self._load(repos, copy_id)
            label = channel_label(channel)
            sid = short_id(item.id)
            language = copy.language
        reasons = "، ".join(esc(reason_text(r)) for r in state.get("review") or [])
        # the visible text is cut before it is escaped (never the HTML): within one message
        translated = truncate(str(state.get("text") or ""), NOTE_CARD_TEXT_CHARS)
        card = (
            f"🌐 ترجمهٔ یادداشت ادمین برای {esc(label)} "
            f"({esc(self._cfg.languages.describe(language))}) — خبر <code>{sid}</code>\n"
            f"دلیل بازبینی: {reasons}\n"
            f"یادداشت اصلی: «{esc(truncate(original, NOTE_CARD_ORIGINAL_CHARS))}»\n— — —\n"
            f"{esc(translated)}"
        )
        await self._notifier.send(card, everyone=True, keyboard=note_keyboard(copy_id, note_id))

    async def decide_note(self, action: str, raw: str, admin_id: int) -> str:
        """An admin's ✅ / ❌ on a translated note's card (``rn:a|r:<copy>.<note>``)."""
        copy_part, _, note_part = raw.partition(".")
        if not (copy_part.isdigit() and note_part.isdigit()):
            return "این دکمه دیگر معتبر نیست."
        copy_id, note_id = int(copy_part), int(note_part)
        state_key = note_state_key(copy_id, note_id)
        now = self._clock.now()
        async with self._db.tx() as repos:
            state = dict(await repos.settings.get_for_update(state_key, None) or {})
            if state.get("status") != "review":
                status = esc(str(state.get("status") or "-"))
                return f"ℹ️ این یادداشت دیگر منتظر تصمیم نیست ({status})."
            state.update(decided_by=admin_id, decided_at=now.isoformat())
            if action == "a":
                state["status"] = "approved"
                event = "route_note_approved"
                reply = "✅ ترجمهٔ یادداشت تأیید شد؛ در دور بعدیِ زمان‌بند زیر نسخهٔ کانال مسیر می‌رود."
            else:
                state["status"] = "rejected"
                event = "route_note_rejected"
                reply = "❌ رد شد؛ این یادداشت به آن کانال نمی‌رود."
            await repos.settings.set(state_key, state, now)
            await repos.logs.add(event, now, copy=copy_id, note=note_id, by=admin_id)
        return reply

    async def _edit_rows(
        self, copy_id: int, send: dict[str, Any], rows: list[PublishedPost], plan: Plan
    ) -> str:
        """Edit the copy's messages in place (the same layout only; never a new message)."""
        rows = sorted(rows, key=lambda r: int((r.details or {}).get("index", 0)))
        ops = plan.ops
        if len(ops) != len(rows) or any(
            op.method != r.method for op, r in zip(ops, rows, strict=False)
        ):
            return "layout_changed"
        chat_id = int(send["chat_id"])
        changed = 0
        for index, (op, row) in enumerate(zip(ops, rows, strict=True)):
            if op.text_kind is None or op.shown == row.text or not row.destination_message_ids:
                continue
            edit = EditService._edit_op(op, chat_id, _ids(row), row.details or {})
            result = await self._publisher.send_op(
                f"routesync:{copy_id}:{index}:{digest(op.shown)[:12]}",
                edit,
                None,
                SendKind.EDIT,
                chat_id,
                send["post_id"],
                None,
                {"edits": row.id, "copy": copy_id},
                ok_errors=NOT_MODIFIED,
                article_id=send["article_id"],
            )
            if result.status == "failed":
                return "failed"
            changed += 1
            async with self._db.tx() as repos:
                await repos.published.set_text(row.id, op.shown, self._clock.now())
        return f"edited:{changed}" if changed else "same"

    # ---------------------------------------------------------------- helpers
    async def _target(
        self,
        repos: Repos,
        copy: RouteCopy,
        item: TelegramPost | Article,
        channel: Channel,
        *,
        draft: dict[str, Any] | None = None,
        text_only: bool = False,
    ) -> PlanInput | None:
        """The copy's messages for the routed channel: the news as its main channel shows it
        (same language), or with the translated text (D-48) — the routed channel's own CTA and
        the news' attribution (golden rule 4) either way."""
        pack = self._cfg.languages.pack(copy.language)
        icons = status_icons(self._cfg)
        if isinstance(item, TelegramPost):
            ctx = await load_context(repos, item, self._cfg, chat_id=channel.chat_id)
            if ctx is None:
                return None
            base = plan_input(item, ctx, self._renderer, self._cfg, text_only=text_only)
            if draft is None:
                return base
            headline = str(draft.get("headline") or "") or None
            body = self._renderer.body(
                body_html=plain_to_html(str(draft.get("text") or "")),
                headline=headline,
                status_label=status_label(item.verification, pack, icons=icons),
                correction=False,
                language=ctx.language,
                breaking=shows_breaking(item, self._cfg),
            )
            # an album item's own caption is the source's text in its own language: not here
            return replace(
                base,
                body=body,
                head=f"🎤 <b>{esc(headline)}</b>" if headline else None,
                item_captions={},
            )
        target = await destination_of_chat(repos, self._cfg, channel.chat_id)
        if target is None:
            return None
        base = article_plan_input(
            item,
            destination=target.channel,
            destination_settings=target.settings,
            renderer=self._renderer,
            cfg=self._cfg,
            language=target.language,
        )
        if draft is None:
            return base
        body = self._renderer.article_body(
            headline=str(draft.get("headline") or "") or item.title,
            summary=str(draft.get("text") or ""),
            excerpt=None,  # the source's own words are in its language: not in this channel
            status_label=status_label(item.verification, pack, icons=icons),
            correction=False,
            language=target.language,
            breaking=shows_breaking(item, self._cfg),
        )
        return replace(base, body=body)

    async def _footer(
        self, repos: Repos, item: TelegramPost | Article, channel: Channel
    ) -> str | None:
        """The attribution + CTA under a withdrawal note (golden rule 4)."""
        if isinstance(item, TelegramPost):
            ctx = await load_context(repos, item, self._cfg, chat_id=channel.chat_id)
            return post_footer(item, ctx, self._renderer) if ctx else None
        target = await destination_of_chat(repos, self._cfg, channel.chat_id)
        if target is None:
            return None
        return self._renderer.article_footer(
            site_name=article_site(item),
            url=item.url,
            cta_text=target.settings.cta_text,
            destination_username=target.channel.username,
            language=target.language,
        )

    async def _main_key(self, repos: Repos, copy: RouteCopy) -> str:
        """What the news' main messages and the correction messages under them show now."""
        rows = await self._item_rows(repos, copy)
        texts = [
            f"{r.idempotency_key}={r.text or ''}"
            for r in rows
            if r.status == SendStatus.SENT.value
            and (
                r.kind in (SendKind.POST.value, SendKind.ARTICLE.value)
                or (
                    r.kind == SendKind.CORRECTION.value
                    and r.idempotency_key.startswith(FOLLOWED_PREFIXES)
                )
            )
        ]
        return digest(*texts)

    async def _main_notes(self, repos: Repos, copy: RouteCopy) -> list[PublishedPost]:
        return [
            r
            for r in await self._item_rows(repos, copy)
            if r.kind == SendKind.CORRECTION.value
            and r.status == SendStatus.SENT.value
            and r.idempotency_key.startswith(NOTE_PREFIX)
            and r.text
        ]

    async def _copy_rows(
        self, repos: Repos, copy: RouteCopy, channel: Channel
    ) -> list[PublishedPost]:
        prefix = f"{copy_key(channel.chat_id, self._ref(copy))}:"
        return [
            r
            for r in await self._item_rows(repos, copy)
            if r.kind == SendKind.ROUTED.value
            and r.status == SendStatus.SENT.value
            and r.idempotency_key.startswith(prefix)
        ]

    @staticmethod
    async def _item_rows(repos: Repos, copy: RouteCopy) -> list[PublishedPost]:
        if copy.telegram_post_id is not None:
            return await repos.published.for_post(copy.telegram_post_id)
        assert copy.article_id is not None
        return await repos.published.for_article(copy.article_id)

    @staticmethod
    def _ref(copy: RouteCopy) -> str:
        return item_key(post_id=copy.telegram_post_id, article_id=copy.article_id)

    def _send_args(
        self, copy: RouteCopy, item: TelegramPost | Article, channel: Channel
    ) -> dict[str, Any]:
        return {
            "key": copy_key(channel.chat_id, self._ref(copy)),
            "kind": SendKind.ROUTED,
            "chat_id": channel.chat_id,
            "post_id": copy.telegram_post_id,
            "article_id": copy.article_id,
            "mode_used": item.mode_used if isinstance(item, TelegramPost) else None,
            "version": item.content_version if isinstance(item, TelegramPost) else None,
        }

    @staticmethod
    async def _item(repos: Repos, copy: RouteCopy) -> TelegramPost | Article | None:
        if copy.telegram_post_id is not None:
            return await repos.posts.get(copy.telegram_post_id)
        if copy.article_id is not None:
            return await repos.articles.get(copy.article_id)
        return None

    async def _load(
        self, repos: Repos, copy_id: int
    ) -> tuple[RouteCopy, TelegramPost | Article, Channel]:
        copy = await repos.copies.get_for_update(copy_id)
        assert copy is not None
        item = await self._item(repos, copy)
        channel = await repos.channels.get(copy.channel_id)
        assert item is not None
        assert channel is not None
        return copy, item, channel

    def _final(self, copy: RouteCopy, status: CopyStatus, reason: str) -> str:
        copy.status = status.value
        copy.reason = reason
        copy.updated_at = self._clock.now()
        return status.value

    async def _sent(
        self, copy_id: int, done: Executed, *, main_key: str, text: dict[str, Any] | None
    ) -> str:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            assert copy is not None
            copy.updated_at = now
            if done.status == "sent":
                copy.status = CopyStatus.SENT.value
                copy.sent_at = copy.sent_at or now
                copy.message_ids = done.message_ids
                copy.main_key = main_key
                copy.error = None
                if text is not None:
                    copy.text, copy.draft = text, None
                await repos.logs.add(
                    "route_copy_sent",
                    now,
                    post_id=copy.telegram_post_id,
                    article_id=copy.article_id,
                    copy=copy_id,
                    messages=len(done.message_ids),
                )
                return "sent"
            if done.status == "uncertain":  # never sent again (golden rule 6)
                copy.status = CopyStatus.UNCERTAIN.value
                copy.error = done.error
                await repos.logs.add(
                    "route_copy_uncertain",
                    now,
                    level="warning",
                    post_id=copy.telegram_post_id,
                    article_id=copy.article_id,
                    copy=copy_id,
                )
                return "uncertain"
        return await self._retry(copy_id, done.error or "failed", telegram=True)

    async def _retry(
        self, copy_id: int, reason: str, *, keep: bool = False, telegram: bool = False
    ) -> str:
        """One attempt used; after the last one: skipped (never sent), failed (Telegram), or
        — an update of a sent copy — the channel keeps its text."""
        routing = self._cfg.pipeline.routing
        now = self._clock.now()
        tell: str | None = None
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            if copy is None:
                return "skip"
            copy.attempts = int(copy.attempts or 0) + 1
            copy.error = reason[:500]
            copy.updated_at = now
            if copy.attempts < routing.max_attempts:
                copy.next_attempt_at = now + timedelta(minutes=routing.retry_minutes)
                return "retry"
            if keep:
                return "failed"
            if copy.sent_at is not None:  # an update that never worked: the old text stays
                copy.status = CopyStatus.SENT.value
                key = digest(self.source_of(await self._load_item(repos, copy))[0])
                copy.draft = {"content_key": key, "failed": reason}
                tell = f"ترجمهٔ تازه ساخته نشد ({esc(reason)}); متن قبلی در کانال مسیر می‌ماند"
            elif telegram:
                copy.status = CopyStatus.FAILED.value
                tell = f"نسخه به کانال مسیر فرستاده نشد ({esc(reason)})"
            else:
                copy.status = CopyStatus.SKIPPED.value
                copy.reason = reason
            await repos.logs.add(
                "route_copy_given_up",
                now,
                level="warning",
                post_id=copy.telegram_post_id,
                article_id=copy.article_id,
                copy=copy_id,
                reason=reason,
            )
        if tell:
            await self._tell(copy_id, tell)
        return "failed" if telegram else "skipped"

    async def _load_item(self, repos: Repos, copy: RouteCopy) -> TelegramPost | Article:
        item = await self._item(repos, copy)
        assert item is not None
        return item

    async def _later(self, copy_id: int, seconds: float) -> None:
        now = self._clock.now()
        async with self._db.tx() as repos:
            copy = await repos.copies.get_for_update(copy_id)
            if copy is not None and copy.status == CopyStatus.PENDING.value:
                copy.next_attempt_at = now + timedelta(seconds=seconds)
                copy.updated_at = now

    async def _tell(self, copy_id: int, what: str) -> None:
        async with self._db.tx() as repos:
            copy = await repos.copies.get(copy_id)
            channel = await repos.channels.get(copy.channel_id) if copy else None
            item = await self._item(repos, copy) if copy else None
        where = esc(channel_label(channel)) if channel else "-"
        sid = short_id(item.id) if item else "-"
        await self._notifier.send(f"🔀 {what} — کانال {where}، خبر <code>{sid}</code>. /routes")


def settled(item: TelegramPost | Article) -> bool:
    """Published and nothing waiting for a human (a source's edit under review)."""
    if isinstance(item, TelegramPost):
        return item.processing_status == PostStatus.PUBLISHED.value and not item.pending_edit
    return item.status == ArticleStatus.PUBLISHED.value


def channel_label(channel: Channel) -> str:
    return f"@{channel.username}" if channel.username else (channel.title or str(channel.chat_id))


__all__ = [
    "RouteService",
    "channel_label",
    "copy_key",
    "copy_keyboard",
    "reason_text",
    "rule_of",
    "settled",
]
