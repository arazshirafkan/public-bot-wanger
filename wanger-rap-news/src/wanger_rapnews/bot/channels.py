"""Registering channels (spec §4, §5, §8). One chat has ONE role, forever: a chat that is or was
the destination can never become a source and the other way round (UNIQUE ``channels.chat_id``
in the database, checked here first for a clear answer) — so the bot can never feed its own
posts back to itself.

Phase 2 (docs/DECISIONS.md D-26): one active destination per language. ``/setdestination
@channel ru`` makes a channel the Russian one and replaces only the previous Russian channel;
a source has a language (``scene``), and its posts go to that language's channel. Without a
language in the command, an existing channel keeps its own, and a new one gets the language its
title and description are written in, if it is configured, otherwise the default.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.keyboards import (
    FALLBACK_FA,
    OVERFLOW_FA,
    cycle_destination,
    cycle_source,
    destination_keyboard,
    source_keyboard,
)
from wanger_rapnews.channel_settings import DestinationConfig, SettingError, SourceSettings
from wanger_rapnews.config.models import AppConfig, LanguagesConfig
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.core.telegram_client import TelegramError
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits
from wanger_rapnews.destinations import (
    Destination,
    active_destinations,
    destination_for,
    every_active,
)
from wanger_rapnews.enums import ChannelRole, JobKind
from wanger_rapnews.ports import WORK_TOPIC, BotApi, Clock, WakeBus
from wanger_rapnews.processing.language import detect_language
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Channel, DestinationSettings, SourceChannelSettings
from wanger_rapnews.storage.repositories import Repos

log = logging.getLogger("wanger_rapnews.channels")


class ChannelError(Exception):
    """A Persian explanation for the admin."""


@dataclass(frozen=True, slots=True)
class ChatInfo:
    chat_id: int
    type: str
    title: str | None
    username: str | None
    description: str | None = None

    @property
    def label(self) -> str:
        return f"@{self.username}" if self.username else (self.title or str(self.chat_id))


@dataclass(frozen=True, slots=True)
class BotRights:
    status: str  # creator | administrator | member | left | kicked | unknown
    can_post: bool = False
    can_edit: bool = False
    can_delete: bool = False

    @property
    def is_admin(self) -> bool:
        return self.status in ("administrator", "creator")


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    keyboard: dict[str, Any] | None = None


def _label(channel: Channel) -> str:
    return f"@{channel.username}" if channel.username else (channel.title or str(channel.chat_id))


class ChannelService:
    def __init__(
        self, db: Database, api: BotApi | None, cfg: AppConfig, clock: Clock, wake: WakeBus
    ) -> None:
        self._db = db
        self._api = api
        self._cfg = cfg
        self._clock = clock
        self._wake = wake
        self._bot_id: int | None = None

    @property
    def languages(self) -> LanguagesConfig:
        return self._cfg.languages

    # ---------------------------------------------------------------- Telegram lookups
    def _require_api(self) -> BotApi:
        if self._api is None:
            raise ChannelError("توکن ربات تنظیم نشده است (WANGER_RAPNEWS_BOT_TOKEN).")
        return self._api

    async def bot_id(self) -> int:
        if self._bot_id is None:
            me = await self._require_api().call("getMe", idempotent=True)
            self._bot_id = int(me["id"])
        return self._bot_id

    async def resolve(self, ref: ChatRef) -> ChatInfo:
        api = self._require_api()
        try:
            chat = await api.call("getChat", {"chat_id": ref.api_value}, idempotent=True)
        except TelegramError as exc:
            raise ChannelError(
                f"کانال {esc(str(ref))} پیدا نشد ({esc(exc.description)}). اگر کانال خصوصی "
                "است، اول ربات را ادمین کانال کنید و شناسهٔ عددی آن (-100…) را بفرستید."
            ) from None
        info = ChatInfo(
            chat_id=int(chat["id"]),
            type=str(chat.get("type", "")),
            title=chat.get("title"),
            username=chat.get("username"),
            description=chat.get("description"),
        )
        if info.type != "channel":
            raise ChannelError(f"{esc(info.label)} کانال نیست (نوع: {esc(info.type)}).")
        return info

    async def rights(self, chat_id: int) -> BotRights:
        api = self._require_api()
        try:
            member = await api.call(
                "getChatMember", {"chat_id": chat_id, "user_id": await self.bot_id()},
                idempotent=True,
            )  # fmt: skip
        except TelegramError:
            return BotRights("unknown")
        return BotRights(
            status=str(member.get("status", "unknown")),
            can_post=bool(member.get("can_post_messages")) or member.get("status") == "creator",
            can_edit=bool(member.get("can_edit_messages")) or member.get("status") == "creator",
            can_delete=bool(member.get("can_delete_messages")) or member.get("status") == "creator",
        )

    # ---------------------------------------------------------------- languages (D-26)
    def _guess_language(self, info: ChatInfo) -> str | None:
        """The language the channel's title and description are written in, if configured."""
        found = detect_language(f"{info.title or ''}\n{info.description or ''}")
        return found if found in self._cfg.languages.languages else None

    def _describe(self, language: str | None) -> str:
        return self._cfg.languages.describe(language)

    async def _no_channel_warning(self, repos: Repos, scene: str) -> str | None:
        if await destination_for(repos, self._cfg, scene) is not None:
            return None
        hours = to_persian_digits(f"{self._cfg.pipeline.telegram.max_wait_hours:g}")
        return (
            f"⚠️ هنوز کانال مقصدی برای زبان {esc(self._describe(scene))} تعیین نشده؛ تا آن موقع "
            f"چیزی از این منبع منتشر نمی‌شود. پست‌ها بدون AI منتظر کانال می‌مانند؛ پستی که بیش "
            f"از {hours} ساعت منتظر بماند، منتشر نمی‌شود. "
            f"<code>/setdestination @channel {scene}</code>"
        )

    # ---------------------------------------------------------------- sources
    async def add_source(self, ref: ChatRef, admin_id: int, scene: str | None = None) -> Reply:
        """``scene``: the language (the destination channel) of its posts — already validated
        by the router; None keeps an existing source's, or guesses a new one's."""
        info = await self.resolve(ref)
        rights = await self.rights(info.chat_id)
        now = self._clock.now()
        async with self._db.tx() as repos:
            existing = await repos.channels.by_chat_id(info.chat_id)
            if existing is not None and existing.role == ChannelRole.DESTINATION.value:
                return Reply(
                    f"⛔️ {esc(info.label)} کانال مقصد است (یا بوده). یک کانال نمی‌تواند هم منبع "
                    "باشد هم مقصد — پست‌های ربات دوباره به خودش برمی‌گشت (حلقه)."
                )
            if existing is not None and existing.active:
                return Reply(f"ℹ️ {esc(info.label)} از قبل منبع است.")
            if existing is not None:
                existing.active = True
                existing.username = info.username.lower() if info.username else None
                existing.title = info.title
                existing.updated_at = now
                channel = existing
                action = "دوباره فعال شد"
            else:
                added = await repos.channels.add(
                    chat_id=info.chat_id,
                    role=ChannelRole.SOURCE,
                    username=info.username,
                    title=info.title,
                    added_by=admin_id,
                    now=now,
                )
                if added is None:  # registered meanwhile in the other role: refuse
                    return Reply(f"⛔️ {esc(info.label)} همین الان با نقش دیگری ثبت شد.")
                channel = added
                action = "به منابع اضافه شد"
            row = await repos.channels.source_settings(channel.id)
            if row is None:
                language = scene or self._guess_language(info) or self._cfg.languages.default
                d = SourceSettings.defaults(self._cfg.pipeline.defaults.source, scene=language)
                await repos.channels.add_source_settings(
                    SourceChannelSettings(
                        channel_id=channel.id,
                        **d.row_values(),
                        updated_by=admin_id,
                        updated_at=now,
                    )
                )
            else:
                if scene is not None:
                    row.scene = scene
                    row.updated_by = admin_id
                    row.updated_at = now
                language = self._cfg.languages.code(row.scene)
            warning = await self._no_channel_warning(repos, language)
            await repos.logs.add(
                "source_added", now, chat_id=info.chat_id, by=admin_id, scene=language
            )
        lines = [
            f"✅ {esc(info.label)} {action}.",
            f"زبان و کانال مقصد: {esc(self._describe(language))}",
        ]
        if warning:
            lines.append(warning)
        if not rights.is_admin:
            lines.append(
                "⚠️ ربات هنوز ادمین این کانال نیست؛ تا ادمین نشود هیچ پستی از آن دریافت نمی‌شود. "
                "بررسی: /testsourcechannel"
            )
        handle = esc(info.label if info.username else str(info.chat_id))
        lines.append(f"تنظیمات: /sourcesettings {handle}")
        if len(self._cfg.languages.codes) > 1:
            other = next(c for c in self._cfg.languages.codes if c != language)
            lines.append(f"تغییر زبان: <code>/sourcesettings {handle} scene {other}</code>")
        return Reply("\n".join(lines))

    async def _find_source(self, repos: Repos, ref: ChatRef) -> Channel | None:
        channel = (
            await repos.channels.by_chat_id(ref.chat_id)
            if ref.chat_id is not None
            else await repos.channels.by_username(ref.username or "")
        )
        if channel is None or channel.role != ChannelRole.SOURCE.value:
            return None
        return channel

    async def remove_source(self, ref: ChatRef, admin_id: int) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            channel = await self._find_source(repos, ref)
            if channel is None:
                return Reply(f"{esc(str(ref))} در فهرست منابع نیست.")
            if not channel.active:
                return Reply(f"ℹ️ {esc(_label(channel))} از قبل غیرفعال است.")
            channel.active = False
            channel.updated_at = now
            await repos.logs.add("source_removed", now, chat_id=channel.chat_id, by=admin_id)
            return Reply(
                f"🗑 {esc(_label(channel))} غیرفعال شد؛ پست‌های تازه‌اش پردازش نمی‌شوند. "
                "(سابقه‌اش حفظ می‌شود؛ با /addsourcechannel دوباره فعال می‌شود.)"
            )

    async def list_sources(self) -> Reply:
        async with self._db.tx() as repos:
            channels = await repos.channels.sources()
            if not channels:
                return Reply("هنوز منبعی ثبت نشده. افزودن: /addsourcechannel @channel")
            lines = ["<b>📡 کانال‌های منبع</b>"]
            for channel in channels:
                s = SourceSettings.of(
                    await repos.channels.source_settings(channel.id),
                    self._cfg.pipeline.defaults.source,
                )
                mode = texts.MODE_FA[s.mode.value] if s.mode else "پیش‌فرض مقصد"
                state = "✅" if channel.active else "⛔️ غیرفعال"
                lines.append(
                    f"{state} {esc(_label(channel))} <code>{channel.chat_id}</code>\n"
                    f"   زبان: {esc(self._describe(s.scene))} · حالت: {mode} · بازبینی: "
                    f"{texts.on_off(s.require_review)} · ویرایش: "
                    f"{texts.EDIT_FA[s.edit_behavior.value]} · اولویت {s.priority}"
                )
            return Reply("\n".join(lines))

    async def test_source(self, ref: ChatRef) -> Reply:
        try:
            info = await self.resolve(ref)
        except ChannelError as exc:
            return Reply(f"🔎 بررسی {esc(str(ref))}\n❌ {exc}")
        rights = await self.rights(info.chat_id)
        async with self._db.tx() as repos:
            channel = await repos.channels.by_chat_id(info.chat_id)
        if channel is None:
            role = "ثبت نشده"
        elif channel.role == ChannelRole.DESTINATION.value:
            role = "مقصد (نمی‌تواند منبع شود)"
        else:
            role = "منبع ✅" if channel.active else "منبع (غیرفعال)"
        status_fa = {
            "creator": "سازنده ✅", "administrator": "ادمین ✅", "member": "عضو عادی ❌",
            "left": "عضو نیست ❌", "kicked": "اخراج‌شده ❌", "unknown": "نامعلوم ❌",
        }  # fmt: skip
        lines = [
            f"🔎 <b>بررسی {esc(info.label)}</b>",
            f"• شناسه: <code>{info.chat_id}</code>",
            f"• عنوان: {esc(info.title or '-')}",
            f"• ثبت در ربات: {role}",
            f"• وضعیت ربات در کانال: {status_fa.get(rights.status, rights.status)}",
        ]
        if rights.is_admin and channel is not None and channel.role == "source" and channel.active:
            lines.append("✅ آماده: پست‌های تازهٔ این کانال دریافت می‌شوند.")
        elif not rights.is_admin:
            lines.append(
                "❌ ربات باید ادمین این کانال باشد تا پست‌هایش را دریافت کند "
                "(Bot API فقط به ادمین‌ها پست کانال را می‌دهد). در تنظیمات کانال، ربات را "
                "به‌عنوان ادمین اضافه کنید (هیچ اجازهٔ خاصی لازم نیست)."
            )
        elif channel is None or channel.role != "source":
            lines.append("ℹ️ ربات دسترسی دارد؛ برای ثبت: /addsourcechannel")
        return Reply("\n".join(lines))

    # ---------------------------------------------------------------- destination
    async def set_destination(
        self, ref: ChatRef, admin_id: int, language: str | None = None
    ) -> Reply:
        """The channel of ``language`` (validated by the router; None: the channel's own
        language if it was a destination, otherwise its guessed language or the default). Only
        the previous channel of the SAME language stops being a destination (D-26)."""
        info = await self.resolve(ref)
        rights = await self.rights(info.chat_id)
        now = self._clock.now()
        async with self._db.tx() as repos:
            existing = await repos.channels.by_chat_id(info.chat_id)
            if existing is not None and existing.role == ChannelRole.SOURCE.value:
                return Reply(
                    f"⛔️ {esc(info.label)} کانال منبع است (یا بوده). یک کانال نمی‌تواند هم منبع "
                    "باشد هم مقصد — پست‌های ربات دوباره به خودش برمی‌گشت (حلقه)."
                )
            if existing is not None:
                existing.active = True
                existing.username = info.username.lower() if info.username else None
                existing.title = info.title
                existing.updated_at = now
                channel = existing
            else:
                added = await repos.channels.add(
                    chat_id=info.chat_id,
                    role=ChannelRole.DESTINATION,
                    username=info.username,
                    title=info.title,
                    added_by=admin_id,
                    now=now,
                )
                if added is None:
                    return Reply(f"⛔️ {esc(info.label)} همین الان با نقش دیگری ثبت شد.")
                channel = added
            row = await repos.channels.destination_settings(channel.id)
            if row is None:
                code = language or self._guess_language(info) or self._cfg.languages.default
                d = DestinationConfig.defaults(self._cfg.pipeline.defaults.destination)
                pack = self._cfg.languages.pack(code)
                await repos.channels.add_destination_settings(
                    DestinationSettings(
                        channel_id=channel.id,
                        **{
                            **d.row_values(),
                            "default_language": code,
                            "cta_text": pack.cta_text or d.cta_text,
                        },
                        updated_by=admin_id,
                        updated_at=now,
                    )
                )
            else:
                code = language or self._cfg.languages.code(row.default_language)
                if row.default_language != code:
                    row.default_language = code
                    row.updated_by = admin_id
                    row.updated_at = now
            replaced = [
                d
                for d in await every_active(repos, self._cfg)
                if d.language == code and d.channel.id != channel.id
            ]
            await repos.channels.deactivate([d.channel.id for d in replaced], now)
            await repos.jobs.wake("publish", now)
            # D-51: the posts and articles that waited for a channel of this language go now
            for kind in (JobKind.PROCESS.value, JobKind.ARTICLE.value):
                await repos.jobs.wake_waiting(kind, "no_destination", now)
            await repos.logs.add(
                "destination_set", now, chat_id=info.chat_id, by=admin_id, language=code
            )
        await self._wake.notify(WORK_TOPIC)
        lines = [f"✅ کانال مقصد: {esc(info.label)} — زبان {esc(self._describe(code))}"]
        if replaced:
            names = "، ".join(esc(d.label) for d in replaced)
            lines.append(f"(به‌جای {names}؛ دیگر پست تازه‌ای به آن نمی‌رود.)")
        if not rights.is_admin or not rights.can_post:
            lines.append(
                "⚠️ ربات باید ادمین این کانال با اجازهٔ «ارسال پیام» باشد؛ تا آن موقع چیزی منتشر "
                "نمی‌شود."
            )
        elif not rights.can_edit:
            lines.append("⚠️ اجازهٔ «ویرایش پیام» ندارد: ویرایش‌های منبع در مقصد اعمال نمی‌شوند.")
        lines.append(
            f"خبرهای منابعِ زبان {esc(code)} به این کانال می‌رود. "
            f"تنظیمات: <code>/destination {code}</code> · آزمایش: <code>/test {code}</code>"
        )
        return Reply("\n".join(lines))

    async def remove_destination(self, ref: ChatRef, admin_id: int) -> Reply:
        """Stops new posts to a channel. Its published posts keep their edits and corrections
        there (message ids belong to that chat)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            channel = await self._find_destination(repos, ref)
            if channel is None:
                return Reply(f"{esc(str(ref))} کانال مقصد نیست.")
            if not channel.active:
                return Reply(f"ℹ️ {esc(_label(channel))} از قبل غیرفعال است.")
            settings = DestinationConfig.of(
                await repos.channels.destination_settings(channel.id),
                self._cfg.pipeline.defaults.destination,
            )
            await repos.channels.deactivate([channel.id], now)
            await repos.logs.add("destination_removed", now, chat_id=channel.chat_id, by=admin_id)
        return Reply(
            f"🗑 {esc(_label(channel))} دیگر کانال مقصد نیست. خبرهای زبان "
            f"{esc(self._describe(settings.default_language))} تا تعیین کانال تازه منتشر نمی‌شوند "
            "(در صف می‌مانند). ویرایش و اصلاحیهٔ پست‌هایی که قبلاً آنجا منتشر شده‌اند هنوز به "
            "همان کانال می‌رود."
        )

    async def _find_destination(self, repos: Repos, ref: ChatRef) -> Channel | None:
        channel = (
            await repos.channels.by_chat_id(ref.chat_id)
            if ref.chat_id is not None
            else await repos.channels.by_username(ref.username or "")
        )
        if channel is None or channel.role != ChannelRole.DESTINATION.value:
            return None
        return channel

    # ---------------------------------------------------------------- settings
    def _source_text(self, channel: Channel, s: SourceSettings, warning: str | None = None) -> str:
        mode = texts.MODE_FA[s.mode.value] if s.mode else "پیش‌فرض مقصد"
        return "\n".join(
            [
                f"<b>⚙️ تنظیمات منبع {esc(_label(channel))}</b>",
                f"scene (زبان و کانال مقصد): {esc(self._describe(s.scene))}",
                *([warning] if warning else []),
                f"reliability (اعتبار منبع): {esc(s.reliability.label_fa)}",
                f"mode (حالت): {mode}",
                f"preserve_media (رسانه): {texts.on_off(s.preserve_media)}",
                f"add_source_link (لینک پست اصلی): {texts.on_off(s.add_source_link)}",
                f"add_destination_link (@مقصد): {texts.on_off(s.add_destination_link)}",
                f"require_review (بازبینی دستی): {texts.on_off(s.require_review)}",
                f"edit_behavior (ویرایش‌ها): {texts.EDIT_FA[s.edit_behavior.value]}",
                f"priority (اولویت): {s.priority}",
                "",
                "تغییر با دکمه‌ها یا: <code>/sourcesettings @channel کلید مقدار</code>",
            ]
        )

    async def source_settings(
        self, ref: ChatRef, key: str | None, value: str | None, admin_id: int
    ) -> Reply:
        async with self._db.tx() as repos:
            channel = await self._find_source(repos, ref)
            if channel is None:
                return Reply(f"{esc(str(ref))} در فهرست منابع نیست.")
            return await self._apply_source(repos, channel, key, value, admin_id)

    async def source_button(self, channel_id: int, key: str, admin_id: int) -> Reply | None:
        async with self._db.tx() as repos:
            channel = await repos.channels.get(channel_id)
            if channel is None or channel.role != ChannelRole.SOURCE.value:
                return None
            current = SourceSettings.of(
                await repos.channels.source_settings(channel.id), self._cfg.pipeline.defaults.source
            )
            change = cycle_source(current, key, self._cfg.languages.codes)
            if change is None:
                return Reply(
                    self._source_text(channel, current), self._source_keyboard(channel, current)
                )
            return await self._apply_source(repos, channel, change[0], change[1], admin_id)

    def _source_keyboard(self, channel: Channel, s: SourceSettings) -> dict[str, Any]:
        return source_keyboard(channel.id, s, self._describe(s.scene))

    async def _apply_source(
        self, repos: Repos, channel: Channel, key: str | None, value: str | None, admin_id: int
    ) -> Reply:
        row = await repos.channels.source_settings(channel.id)
        current = SourceSettings.of(row, self._cfg.pipeline.defaults.source)
        if key is not None:
            if value is None:
                return Reply(
                    "مقدار را هم بنویسید: <code>/sourcesettings @channel کلید مقدار</code>"
                )
            try:
                current = current.with_value(key, value, languages=self._cfg.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            now = self._clock.now()
            if row is None:
                row = SourceChannelSettings(channel_id=channel.id, **current.row_values())
                await repos.channels.add_source_settings(row)
            for name, val in current.row_values().items():
                setattr(row, name, val)
            row.updated_by = admin_id
            row.updated_at = now
            await repos.logs.add(
                "source_setting", now, chat_id=channel.chat_id, key=key, value=value, by=admin_id
            )
        warning = await self._no_channel_warning(repos, self._cfg.languages.code(current.scene))
        return Reply(
            self._source_text(channel, current, warning), self._source_keyboard(channel, current)
        )

    def _destination_text(self, channel: Channel, d: DestinationConfig) -> str:
        state = "" if channel.active else " (⛔️ غیرفعال)"
        return "\n".join(
            [
                f"<b>📢 کانال مقصد: {esc(_label(channel))}</b>{state}",
                f"language (زبان کانال): {esc(self._describe(d.default_language))}",
                f"default_mode (حالت پیش‌فرض): {texts.MODE_FA[d.default_mode.value]}",
                f"auto_publish (انتشار خودکار): {texts.on_off(d.auto_publish)}",
                f"minimum_confidence: {d.minimum_confidence} · minimum_importance: "
                f"{d.minimum_importance} (فقط حالت‌های AI)",
                f"cta_text: {esc(d.cta_text)}",
                f"caption_overflow (کپشن بلند): {OVERFLOW_FA[d.caption_overflow.value]}",
                f"edit_fallback (خطای ویرایش): {FALLBACK_FA[d.edit_fallback.value]}",
                f"mirror_deletes (حذف در مقصد): {texts.on_off(d.mirror_deletes)}",
                "",
                "تغییر با دکمه‌ها یا: <code>/destination "
                f"{esc(self._cfg.languages.code(d.default_language))} کلید مقدار</code>",
            ]
        )

    def _destination_list(self, destinations: list[Destination]) -> Reply:
        lines = ["<b>📢 کانال‌های مقصد</b> (هر زبان یک کانال)"]
        for d in destinations:
            lines.append(
                f"• {esc(self._describe(d.language))}: {esc(d.label)} — "
                f"<code>/destination {d.language}</code>"
            )
        lines.append("افزودن یا جایگزینی: <code>/setdestination @channel زبان</code>")
        return Reply("\n".join(lines))

    async def destination(
        self,
        target: str | ChatRef | None,
        key: str | None,
        value: str | None,
        admin_id: int,
    ) -> Reply:
        """``target``: a language code, a channel, or None — the only destination (or the
        list of them when there are several)."""
        async with self._db.tx() as repos:
            if isinstance(target, ChatRef):
                channel = await self._find_destination(repos, target)
                if channel is None:
                    return Reply(f"{esc(str(target))} کانال مقصد نیست.")
            elif target is not None:
                found = await destination_for(repos, self._cfg, target)
                if found is None:
                    return Reply(
                        f"برای زبان {esc(self._describe(target))} کانال مقصدی تعیین نشده. "
                        f"<code>/setdestination @channel {esc(target)}</code>"
                    )
                channel = found.channel
            else:
                destinations = await active_destinations(repos, self._cfg)
                if not destinations:
                    return Reply("هنوز کانال مقصدی تعیین نشده. /setdestination @channel")
                if len(destinations) > 1:
                    reply = self._destination_list(destinations)
                    if key is None:
                        return reply
                    return Reply(
                        "چند کانال مقصد دارید؛ زبان را هم بنویسید: "
                        "<code>/destination ru کلید مقدار</code>\n\n" + reply.text
                    )
                channel = destinations[0].channel
            return await self._apply_destination(repos, channel, key, value, admin_id)

    async def destination_button(self, channel_id: int, key: str, admin_id: int) -> Reply | None:
        async with self._db.tx() as repos:
            channel = await repos.channels.get(channel_id)
            if channel is None or channel.role != ChannelRole.DESTINATION.value:
                return None
            current = DestinationConfig.of(
                await repos.channels.destination_settings(channel.id),
                self._cfg.pipeline.defaults.destination,
            )
            change = cycle_destination(current, key)
            if change is None:
                return Reply(
                    self._destination_text(channel, current),
                    destination_keyboard(channel.id, current),
                )
            return await self._apply_destination(repos, channel, change[0], change[1], admin_id)

    async def _apply_destination(
        self, repos: Repos, channel: Channel, key: str | None, value: str | None, admin_id: int
    ) -> Reply:
        row = await repos.channels.destination_settings(channel.id)
        current = DestinationConfig.of(row, self._cfg.pipeline.defaults.destination)
        if key is not None:
            if value is None:
                return Reply("مقدار را هم بنویسید: <code>/destination کلید مقدار</code>")
            try:
                current = current.with_value(key, value, languages=self._cfg.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            taken = await self._language_taken(repos, channel, current.default_language)
            if taken is not None:
                return Reply(
                    f"❌ زبان {esc(self._describe(current.default_language))} از قبل کانال مقصد "
                    f"دارد ({esc(taken.label)}). برای جایگزینی: <code>/setdestination "
                    f"{esc(_label(channel))} {esc(current.default_language)}</code>"
                )
            now = self._clock.now()
            if row is None:
                row = DestinationSettings(channel_id=channel.id, **current.row_values())
                await repos.channels.add_destination_settings(row)
            for name, val in current.row_values().items():
                setattr(row, name, val)
            row.updated_by = admin_id
            row.updated_at = now
            await repos.logs.add(
                "destination_setting",
                now,
                chat_id=channel.chat_id,
                key=key,
                value=value,
                by=admin_id,
            )
        return Reply(
            self._destination_text(channel, current), destination_keyboard(channel.id, current)
        )

    async def _language_taken(
        self, repos: Repos, channel: Channel, language: str
    ) -> Destination | None:
        """Another ACTIVE channel of this language (one channel per language, D-26)."""
        if not channel.active:
            return None
        code = self._cfg.languages.code(language)
        for d in await every_active(repos, self._cfg):
            if d.language == code and d.channel.id != channel.id:
                return d
        return None
