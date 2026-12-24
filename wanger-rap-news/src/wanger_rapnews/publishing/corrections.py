"""``/correct`` (spec §11 Phase 5, docs/DECISIONS.md D-43): an admin corrects a news the bot
published.

- ``/correct <id> edit <text>``: the published message gets the admin's text (a short first line
  and an empty line make the new headline). The attribution, the «📌» line and «🚨» stay
  (golden rule 4). Telegram may refuse the edit (a caption grown past its limit, a message that
  is gone): then the channel's ``edit_fallback`` decides (spec §4) — a «⚠️ اصلاح خبر» reply with
  the corrected text, or only a log and a word to the admin.
- ``/correct <id> delete [reason]``: the news is withdrawn. Its messages are deleted from the
  channel, but Telegram deletes a message only within 48 hours of sending it (Bot API
  ``deleteMessage``), so an older one gets a «⚠️ اصلاح خبر» reply saying the channel withdrew it
  (ARCHITECTURE.md §4). A withdrawn item is never edited again nor listed in a daily brief.
- ``/correct <id> <text>``: a «⚠️ اصلاح خبر» reply with the admin's text under the original.

Every correction is a ``corrections`` row; every message goes through claim → send → record
under its own key, so a retried command never sends twice.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits, truncate
from wanger_rapnews.destinations import destination_of_chat
from wanger_rapnews.enums import (
    ArticleStatus,
    CorrectionKind,
    CorrectionStatus,
    EditFallback,
    PostStatus,
    SendKind,
    SendStatus,
)
from wanger_rapnews.ports import BotApi, Clock
from wanger_rapnews.processing.article_review import resolve
from wanger_rapnews.publishing.compose import (
    CORRECTION_META,
    article_site,
    load_context,
    post_footer,
)
from wanger_rapnews.publishing.edits import EditService
from wanger_rapnews.publishing.fit import visible_len
from wanger_rapnews.publishing.publisher import PublishService
from wanger_rapnews.publishing.render import Renderer, plain_to_html
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Correction, PublishedPost, TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

log = logging.getLogger("wanger_rapnews.corrections")

#: Telegram's limit of one text message (counted after the HTML is parsed)
TEXT_LIMIT = 4096

USAGE = (
    "<b>✏️ اصلاح یک خبر منتشرشده</b>\n"
    "<code>/correct &lt;id&gt; edit &lt;متن درست&gt;</code> — ویرایش همان پیام در کانال "
    "(خط اول + یک خط خالی = تیتر تازه)\n"
    "<code>/correct &lt;id&gt; delete [دلیل]</code> — پس‌گرفتن خبر: حذف از کانال (تا ۴۸ ساعت؛ "
    "بعد از آن یک «⚠️ اصلاح خبر»)\n"
    "<code>/correct &lt;id&gt; &lt;متن&gt;</code> — یک «⚠️ اصلاح خبر» زیر خبر\n"
    "متن را به زبان همان کانال بنویسید. فهرست اصلاحیه‌ها: /corrections"
)

_EDIT_WORDS = ("edit", "ویرایش")
_DELETE_WORDS = ("delete", "حذف")


@dataclass(frozen=True, slots=True)
class _Target:
    """What one correction works on (read in the first transaction)."""

    item_id: uuid.UUID
    is_post: bool
    sid: str
    chat_id: int
    language: str
    fallback: EditFallback
    #: the original's first message (a note replies to it)
    reply_to: int | None
    version: int
    #: every message of the news in the channel: the post or article and its notes
    message_ids: list[int]
    #: when its first message went out (deleteMessage works for 48 hours)
    published_at: Any
    #: the note's attribution under it (golden rule 4)
    footer: str


def parse(args: str) -> tuple[str, CorrectionKind, str] | None:
    """(id, kind, text) of ``/correct``'s arguments; None: show the usage."""
    parts = args.strip().split(maxsplit=1)
    if len(parts) < 2:
        return None
    raw, rest = parts
    head = rest.split(maxsplit=1)
    verb = head[0].lower()
    if verb in _EDIT_WORDS or verb in _DELETE_WORDS:
        text = head[1].strip() if len(head) > 1 else ""
        kind = CorrectionKind.EDIT if verb in _EDIT_WORDS else CorrectionKind.DELETE
        if kind is CorrectionKind.EDIT and not text:
            return None
        return raw, kind, text
    return raw, CorrectionKind.NOTE, rest.strip()


class CorrectionService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        api: BotApi | None,
        publisher: PublishService,
        edits: EditService,
        renderer: Renderer,
        clock: Clock,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._api = api
        self._publisher = publisher
        self._edits = edits
        self._renderer = renderer
        self._clock = clock

    # ---------------------------------------------------------------- the command
    async def correct(self, args: str, admin_id: int) -> str:
        parsed = parse(args)
        if parsed is None:
            return USAGE
        raw, kind, text = parsed
        limit = self._cfg.pipeline.corrections.max_text_chars
        if len(text) > limit:
            return f"متن بلندتر از {to_persian_digits(str(limit))} نویسه است؛ کوتاه‌ترش کنید."
        if self._api is None:
            return "توکن ربات تنظیم نیست؛ اصلاح در کانال ممکن نیست."
        now = self._clock.now()
        async with self._db.tx() as repos:
            found = await resolve(repos, raw)
            if isinstance(found, str):
                return found
            problem = self._not_correctable(found)
            if problem is not None:
                return problem
            target = await self._target(repos, found)
            if isinstance(target, str):
                return target
            note_html = None
            if kind is CorrectionKind.NOTE:
                note_html = self._note_html(text, target)
                if visible_len(note_html) > TEXT_LIMIT:
                    return "یادداشت با نام منبع از ۴۰۹۶ نویسه بیشتر می‌شود؛ کوتاه‌ترش کنید."
            row = await repos.corrections.add(
                Correction(
                    telegram_post_id=found.id if target.is_post else None,
                    article_id=None if target.is_post else found.id,
                    kind=kind.value,
                    status=CorrectionStatus.PENDING.value,
                    text=text or None,
                    admin_id=admin_id,
                    destination_chat_id=target.chat_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            correction_id = row.id
            if kind is CorrectionKind.EDIT:  # the item's text from now on (compose.py)
                found.meta = {
                    **(found.meta or {}),
                    CORRECTION_META: {
                        "text": text,
                        "by": admin_id,
                        "at": now.isoformat(),
                        "id": correction_id,
                    },
                }
                found.updated_at = now
            await self._log(repos, target, "correction_requested", kind=kind.value, by=admin_id)
        if kind is CorrectionKind.EDIT:
            status, result, error, reply = await self._edit(target, correction_id)
        elif kind is CorrectionKind.DELETE:
            status, result, error, reply = await self._delete(target, correction_id, text)
        else:
            assert note_html is not None
            status, result, error, reply = await self._note(target, correction_id, note_html)
        async with self._db.tx() as repos:
            row_now = await repos.corrections.get(correction_id)
            if row_now is not None:
                row_now.status = status.value
                row_now.result = result
                row_now.error = error
                row_now.updated_at = self._clock.now()
            if kind is CorrectionKind.DELETE and status is not CorrectionStatus.FAILED:
                item = await self._item_for_update(repos, target)
                if item is not None:
                    item.withdrawn_at = self._clock.now()
                    item.updated_at = self._clock.now()
            await self._log(
                repos, target, f"correction_{status.value}", kind=kind.value, error=error
            )
        return reply

    # ---------------------------------------------------------------- the three kinds
    async def _edit(
        self, target: _Target, correction_id: int
    ) -> tuple[CorrectionStatus, dict[str, Any], str | None, str]:
        key = f"correct:{correction_id}"
        sid = target.sid
        if target.is_post:
            outcome = await self._edits.refresh_post(target.item_id, key)
        else:
            outcome = await self._edits.edit_article_status(
                target.item_id, key, purpose="correction"
            )
        if outcome == "edited:0":
            return (
                CorrectionStatus.DONE,
                {"edit": outcome},
                None,
                f"متن تازه با آنچه در کانال است یکی است؛ پیام <code>{sid}</code> تغییری نکرد.",
            )
        if outcome.startswith("edited:"):
            count = to_persian_digits(outcome.split(":", 1)[1])
            return (
                CorrectionStatus.DONE,
                {"edit": outcome},
                None,
                f"✏️ خبر <code>{sid}</code> در کانال ویرایش شد ({count} پیام).",
            )
        if outcome == "uncertain":
            return (
                CorrectionStatus.DONE,
                {"edit": outcome},
                None,
                f"✏️ ویرایش خبر <code>{sid}</code> فرستاده شد، ولی پاسخ تلگرام معلوم نیست؛ "
                "کانال را نگاه کنید (دوباره فرستاده نمی‌شود).",
            )
        reason = texts.EDIT_OUTCOME_FA.get(outcome, outcome)
        if target.fallback is not EditFallback.CORRECTION:
            return (
                CorrectionStatus.FALLBACK,
                {"edit": outcome, "fallback": EditFallback.LOG.value},
                outcome,
                f"✏️ ویرایش در جای خبر <code>{sid}</code> ممکن نبود ({esc(reason)}). طبق تنظیم "
                "کانال (edit_fallback = log) چیزی منتشر نشد؛ متن درست ذخیره شد. برای انتشار "
                f"«⚠️ اصلاح خبر»: <code>/correct {sid} &lt;متن&gt;</code>",
            )
        fallback_key = f"correction:{target.item_id}:c{correction_id}"
        if target.is_post:
            sent = await self._publisher.send_correction(
                target.item_id,
                target.version,
                f"/correct {correction_id}",
                key=fallback_key,
                record=False,
            )
        else:
            done = await self._publisher.send_article_correction(target.item_id, fallback_key)
            sent = done.status
        if sent == "sent":
            return (
                CorrectionStatus.FALLBACK,
                {"edit": outcome, "fallback": EditFallback.CORRECTION.value},
                outcome,
                f"✏️ ویرایش در جای خبر <code>{sid}</code> ممکن نبود ({esc(reason)})؛ طبق تنظیم "
                "کانال، «⚠️ اصلاح خبر» با متن درست زیر آن منتشر شد.",
            )
        return (
            CorrectionStatus.FAILED,
            {"edit": outcome, "fallback": EditFallback.CORRECTION.value, "sent": sent},
            f"{outcome}; correction: {sent}",
            f"❌ نه ویرایش خبر <code>{sid}</code> شد ({esc(reason)}) و نه «⚠️ اصلاح خبر» "
            f"فرستاده شد ({esc(sent)}). جزئیات: /post {sid}",
        )

    async def _delete(
        self, target: _Target, correction_id: int, reason: str
    ) -> tuple[CorrectionStatus, dict[str, Any], str | None, str]:
        sid = target.sid
        hours = self._cfg.pipeline.corrections.delete_max_hours
        age = self._clock.now() - target.published_at
        error: str | None = None
        if age <= timedelta(hours=hours):
            assert self._api is not None
            try:
                await self._api.call(
                    "deleteMessages",
                    {"chat_id": target.chat_id, "message_ids": target.message_ids[:100]},
                )
            except TelegramError as exc:
                error = exc.description
            else:
                count = to_persian_digits(str(len(target.message_ids)))
                return (
                    CorrectionStatus.DONE,
                    {"deleted": target.message_ids},
                    None,
                    f"🗑 خبر <code>{sid}</code> از کانال پاک شد ({count} پیام). دیگر ویرایش "
                    "نمی‌شود و در گزارش روزانه هم نمی‌آید.",
                )
        else:
            error = "older_than_48h"
        pack = self._cfg.languages.pack(target.language)
        body = "\n\n".join(part for part in (pack.withdrawn or "", reason) if part.strip())
        note = self._note_html(body or "⛔️", target)
        done = await self._publisher.send_note(
            key=f"withdraw:{correction_id}",
            chat_id=target.chat_id,
            reply_to=target.reply_to,
            text_html=note,
            post_id=target.item_id if target.is_post else None,
            article_id=None if target.is_post else target.item_id,
        )
        why = (
            "تلگرام پیامِ قدیمی‌تر از ۴۸ ساعت را پاک نمی‌کند"
            if error == "older_than_48h"
            else f"پاک‌کردن نشد: {esc(error or '-')}"
        )
        if done.status == "sent":
            return (
                CorrectionStatus.FALLBACK,
                {"deleted": [], "note": done.message_ids},
                error,
                f"🗑 {why}؛ به‌جایش «⚠️ اصلاح خبر» با متن پس‌گرفتن زیر خبر <code>{sid}</code> "
                "منتشر شد. اگر بخواهید، پیام اصلی را خودتان در کانال پاک کنید. خبر پس‌گرفته "
                "ثبت شد (دیگر ویرایش نمی‌شود و در گزارش روزانه نمی‌آید).",
            )
        return (
            CorrectionStatus.FAILED,
            {"deleted": [], "note_status": done.status},
            f"{error}; note: {done.error or done.status}",
            f"❌ خبر <code>{sid}</code> پاک نشد ({why}) و «⚠️ اصلاح خبر» هم فرستاده نشد "
            f"({esc(done.error or done.status)}).",
        )

    async def _note(
        self, target: _Target, correction_id: int, note_html: str
    ) -> tuple[CorrectionStatus, dict[str, Any], str | None, str]:
        done = await self._publisher.send_note(
            key=f"note:{correction_id}",
            chat_id=target.chat_id,
            reply_to=target.reply_to,
            text_html=note_html,
            post_id=target.item_id if target.is_post else None,
            article_id=None if target.is_post else target.item_id,
        )
        if done.status == "sent":
            return (
                CorrectionStatus.DONE,
                {"note": done.message_ids},
                None,
                f"⚠️ «اصلاح خبر» زیر خبر <code>{target.sid}</code> منتشر شد.",
            )
        if done.status == "uncertain":
            return (
                CorrectionStatus.DONE,
                {"note_status": "uncertain"},
                done.error,
                "⚠️ «اصلاح خبر» فرستاده شد، ولی پاسخ تلگرام معلوم نیست؛ کانال را نگاه کنید "
                "(دوباره فرستاده نمی‌شود).",
            )
        return (
            CorrectionStatus.FAILED,
            {"note_status": done.status},
            done.error,
            f"❌ «اصلاح خبر» فرستاده نشد: {esc(done.error or done.status)}",
        )

    # ---------------------------------------------------------------- /corrections
    async def list_text(self) -> str:
        limit = self._cfg.pipeline.corrections.list_limit
        zone = self._cfg.languages.pack(None).timezone
        async with self._db.tx() as repos:
            rows = await repos.corrections.recent(limit)
        if not rows:
            return "هنوز هیچ اصلاحیه‌ای ثبت نشده است."
        lines = ["<b>✏️ آخرین اصلاحیه‌ها</b>"]
        for row in rows:
            item = row.telegram_post_id or row.article_id
            kind = texts.CORRECTION_KIND_FA.get(row.kind, row.kind)
            status = texts.CORRECTION_STATUS_FA.get(row.status, row.status)
            who = "ربات" if row.admin_id is None else f"ادمین {row.admin_id}"
            preview = f" — {esc(truncate(' '.join(row.text.split()), 60))}" if row.text else ""
            lines.append(
                f"• #{to_persian_digits(str(row.id))} {kind} · "
                f"<code>{short_id(item) if item else '-'}</code> · {status} · "
                f"{texts.admin_clock(row.created_at, zone)} · {who}{preview}"
            )
        lines.append("\n" + USAGE.split("\n", 1)[1].split("\n")[0])
        return "\n".join(lines)

    # ---------------------------------------------------------------- helpers
    def _not_correctable(self, item: TelegramPost | Article) -> str | None:
        sid = short_id(item.id)
        status = item.processing_status if isinstance(item, TelegramPost) else item.status
        published = (
            PostStatus.PUBLISHED.value
            if isinstance(item, TelegramPost)
            else ArticleStatus.PUBLISHED.value
        )
        if item.withdrawn_at is not None:
            return f"خبر <code>{sid}</code> قبلاً پس گرفته شده است."
        if status != published:
            label = texts.STATUS_FA.get(status, status)
            return (
                f"خبر <code>{sid}</code> هنوز در کانال منتشر نشده (وضعیت: {label})؛ "
                f"برای خبری که منتظر است: /reject {sid}"
            )
        return None

    async def _target(self, repos: Repos, item: TelegramPost | Article) -> _Target | str:
        sid = short_id(item.id)
        if isinstance(item, TelegramPost):
            rows = [
                *await repos.published.for_post(item.id, SendKind.POST.value),
                *await repos.published.for_post(item.id, SendKind.CORRECTION.value),
            ]
        else:
            rows = await repos.published.for_article(item.id)
        sent = [
            r
            for r in rows
            if r.status == SendStatus.SENT.value
            and r.destination_message_ids
            and r.kind in (SendKind.POST.value, SendKind.ARTICLE.value, SendKind.CORRECTION.value)
        ]
        main = sorted(
            (r for r in sent if r.kind != SendKind.CORRECTION.value),
            key=lambda r: int((r.details or {}).get("index", 0)),
        )
        if not main:
            return f"پیام خبر <code>{sid}</code> در کانال پیدا نشد (جزئیات: /post {sid})."
        chat_id = main[0].destination_chat_id
        target = await destination_of_chat(repos, self._cfg, chat_id)
        if target is None:
            return "کانالی که این خبر در آن منتشر شد دیگر کانال مقصد نیست."
        if isinstance(item, TelegramPost):
            ctx = await load_context(repos, item, self._cfg, chat_id=chat_id)
            if ctx is None:
                return "کانالی که این خبر در آن منتشر شد دیگر کانال مقصد نیست."
            footer = post_footer(item, ctx, self._renderer)
            version = item.content_version
        else:
            footer = self._renderer.article_footer(
                site_name=article_site(item),
                url=item.url,
                cta_text=target.settings.cta_text,
                destination_username=target.channel.username,
                language=target.language,
            )
            version = 0
        message_ids = list(
            dict.fromkeys(int(m) for r in sent if r.destination_chat_id == chat_id for m in _ids(r))
        )
        return _Target(
            item_id=item.id,
            is_post=isinstance(item, TelegramPost),
            sid=sid,
            chat_id=chat_id,
            language=target.language,
            fallback=target.settings.edit_fallback,
            reply_to=_ids(main[0])[0],
            version=version,
            message_ids=message_ids,
            published_at=min(r.published_at or r.claimed_at for r in main),
            footer=footer,
        )

    def _note_html(self, text: str, target: _Target) -> str:
        body = self._renderer.body(
            body_html=plain_to_html(text), correction=True, language=target.language
        )
        return f"{body}\n\n{target.footer}"

    @staticmethod
    async def _item_for_update(repos: Repos, target: _Target) -> TelegramPost | Article | None:
        if target.is_post:
            return await repos.posts.get_for_update(target.item_id)
        return await repos.articles.get_for_update(target.item_id)

    async def _log(self, repos: Repos, target: _Target, event: str, **context: Any) -> None:
        await repos.logs.add(
            event,
            self._clock.now(),
            post_id=target.item_id if target.is_post else None,
            article_id=None if target.is_post else target.item_id,
            **context,
        )


def _ids(row: PublishedPost) -> list[int]:
    return [int(m) for m in row.destination_message_ids or []]
