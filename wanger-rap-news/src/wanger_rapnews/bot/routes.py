"""``/route`` and ``/routes`` (Phase 6, docs/DECISIONS.md D-47, D-48): routed channels.

A routed channel is a destination row that is not the main channel of its language (the loop
guard and "a destination is never a source" hold as for every destination); its rule is a
``routes`` row. Every rule change sets ``since`` to now: a rule never reaches back to news
published before it (no flood of old news). ``/destination <channel> …`` changes its CTA and its
other settings, like every destination's.
"""

from __future__ import annotations

from datetime import datetime

from wanger_rapnews.bot.channels import ChannelService, Reply
from wanger_rapnews.bot.parsing import chat_ref
from wanger_rapnews.bot.texts import CATEGORY_FA
from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits
from wanger_rapnews.enums import ChannelRole, CopyStatus
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.language import detect_language
from wanger_rapnews.processing.routes import (
    RuleError,
    parse_categories,
    parse_importance,
    parse_scenes,
    parse_switch,
)
from wanger_rapnews.publishing.routing import channel_label
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Channel, DestinationSettings, Route
from wanger_rapnews.storage.repositories import Repos

USAGE = (
    "🔀 <b>کانال‌های مسیر</b> — نسخه‌ای از خبرهای منتشرشده، طبق یک قاعده:\n"
    "<code>/route add @channel [fa|ru]</code> — کانال مسیر تازه (زبانش: زبان خودِ کانال)\n"
    "<code>/route @channel</code> — قاعدهٔ آن\n"
    "<code>/route @channel scenes fa,ru</code> — خبرهای کدام صحنه‌ها\n"
    "<code>/route @channel categories album,ep,single</code> (یا <code>all</code>)\n"
    "<code>/route @channel breaking on|off</code> — خبر فوری\n"
    "<code>/route @channel importance 70</code> (یا <code>off</code>) — اهمیت رویداد\n"
    "<code>/route @channel on|off</code> · <code>/route remove @channel</code> · /routes\n"
    "شرط‌ها «یکی کافی است»؛ بدون شرط یعنی همهٔ خبرهای آن صحنه‌ها. هر تغییر فقط برای خبرهای بعد از "
    "آن است. CTA و تنظیمات دیگر: <code>/destination @channel</code>"
)
FIELDS = ("scenes", "categories", "breaking", "importance")
STATUS_FA = {
    CopyStatus.SENT.value: "فرستاده",
    CopyStatus.REVIEW.value: "منتظر تأیید",
    CopyStatus.PENDING.value: "در صف",
    CopyStatus.FAILED.value: "ناموفق",
    CopyStatus.SKIPPED.value: "کنار گذاشته",
    CopyStatus.REJECTED.value: "ردشده",
    CopyStatus.UNCERTAIN.value: "نامعلوم",
    CopyStatus.WITHDRAWN.value: "پس‌گرفته",
}


class RouteAdmin:
    def __init__(
        self, db: Database, cfg: AppConfig, clock: Clock, channels: ChannelService
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._channels = channels

    # ---------------------------------------------------------------- /route
    async def route(self, args: str, admin_id: int) -> Reply:
        words = args.split()
        if not words:
            return Reply(USAGE)
        if words[0].lower() in ("add", "remove"):
            if len(words) < 2 or len(words) > 3:
                return Reply(USAGE)
            ref = chat_ref(words[1])
            if isinstance(ref, str):
                return Reply(f"❌ {ref}")
            if words[0].lower() == "remove":
                return await self.switch(ref, False, admin_id, removed=True)
            language = words[2].lower() if len(words) == 3 else None
            if language is not None and language not in self._cfg.languages.codes:
                return Reply(self._unknown_language(language))
            return await self.add(ref, language, admin_id)
        ref = chat_ref(words[0])
        if isinstance(ref, str):
            return Reply(f"❌ {ref}")
        if len(words) == 1:
            return await self.show(ref)
        field = words[1].lower()
        value = " ".join(words[2:])
        if field in ("on", "off") and len(words) == 2:
            return await self.switch(ref, field == "on", admin_id)
        if field not in FIELDS or not value:
            return Reply(USAGE)
        return await self.update(ref, field, value, admin_id)

    async def add(self, ref: ChatRef, language: str | None, admin_id: int) -> Reply:
        info = await self._channels.resolve(ref)  # ChannelError → the router's «❌ …»
        rights = await self._channels.rights(info.chat_id)
        now = self._clock.now()
        async with self._db.tx() as repos:
            existing = await repos.channels.by_chat_id(info.chat_id)
            if existing is not None and existing.role == ChannelRole.SOURCE.value:
                return Reply(
                    f"⛔️ {esc(info.label)} کانال منبع است (یا بوده). کانال مقصد هیچ‌وقت منبع "
                    "نیست (قانون طلایی ۵) — پست‌های ربات دوباره به خودش برمی‌گشت."
                )
            if existing is None:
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
                channel.active = False  # not the main channel of its language (D-47)
            else:
                channel = existing
                channel.username = info.username.lower() if info.username else None
                channel.title = info.title
                channel.updated_at = now
            main = bool(channel.active)
            row = await repos.channels.destination_settings(channel.id)
            if row is None:
                guessed = detect_language(f"{info.title or ''}\n{info.description or ''}")
                code = (
                    language
                    or (guessed if guessed in self._cfg.languages.languages else None)
                    or self._cfg.languages.default
                )
                defaults = DestinationConfig.defaults(self._cfg.pipeline.defaults.destination)
                pack = self._cfg.languages.pack(code)
                await repos.channels.add_destination_settings(
                    DestinationSettings(
                        channel_id=channel.id,
                        **{
                            **defaults.row_values(),
                            "default_language": code,
                            "cta_text": pack.cta_text or defaults.cta_text,
                        },
                        updated_by=admin_id,
                        updated_at=now,
                    )
                )
            else:
                code = self._cfg.languages.code(row.default_language)
                if language is not None and language != code:
                    if main:
                        return Reply(
                            f"⛔️ {esc(info.label)} کانال اصلی زبان {esc(code)} است؛ زبانش را با "
                            "<code>/setdestination</code> عوض کنید."
                        )
                    row.default_language = code = language
                    row.updated_by = admin_id
                    row.updated_at = now
            route = await repos.routes.for_channel(channel.id)
            if route is None:
                others = [c for c in self._cfg.languages.codes if c != code]
                route = await repos.routes.add(
                    Route(
                        channel_id=channel.id,
                        # a main channel already gets its own language's news: by default the
                        # other scenes' breaking news; a routed channel: its language's news
                        scenes=others if main else [code],
                        categories=None,
                        breaking=main,
                        min_importance=None,
                        active=True,
                        since=now,
                        created_by=admin_id,
                        updated_by=admin_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                route.active = True
                route.since = now
                route.updated_by = admin_id
                route.updated_at = now
            await repos.logs.add(
                "route_added", now, chat_id=info.chat_id, by=admin_id, language=code, main=main
            )
            text = await self._describe(repos, route, channel, code)
        lines = [f"✅ {text}"]
        if main:
            lines.append(
                "این کانال اصلی زبان خودش است و خبرهای آن زبان را از قبل می‌گیرد؛ قاعده فقط خبرهای "
                "دیگری را اضافه می‌کند (پیش‌فرض: خبرهای فوری صحنه‌های دیگر، ترجمه‌شده)."
            )
        if not rights.is_admin or not rights.can_post:
            lines.append(
                "⚠️ ربات باید ادمین این کانال با اجازهٔ «ارسال پیام» باشد؛ تا آن موقع چیزی به آن "
                "نمی‌رود."
            )
        elif not rights.can_edit:
            lines.append("⚠️ اجازهٔ «ویرایش پیام» ندارد: اصلاح‌ها در نسخه‌ها اعمال نمی‌شوند.")
        lines.append(
            "نسخه‌ها از خبرهای بعد از همین لحظه ساخته می‌شوند. شرط: "
            f"<code>/route {esc(_ref_text(channel))} categories album,ep</code> — همه: "
            "<code>/route</code>"
        )
        return Reply("\n".join(lines))

    async def switch(
        self, ref: ChatRef, on: bool, admin_id: int, *, removed: bool = False
    ) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            found = await self._find(repos, ref)
            if isinstance(found, str):
                return Reply(found)
            route, channel, code = found
            route.active = on
            route.since = now  # never back to earlier news
            route.updated_by = admin_id
            route.updated_at = now
            await repos.logs.add(
                "route_removed" if removed else "route_switched",
                now,
                chat_id=channel.chat_id,
                by=admin_id,
                active=on,
            )
            text = await self._describe(repos, route, channel, code)
        if removed:
            return Reply(
                f"🗑 مسیر {esc(channel_label(channel))} برداشته شد: نسخهٔ تازه‌ای به آن نمی‌رود. "
                "نسخه‌های منتشرشده سر جایشان می‌مانند و اگر خبرشان پس گرفته شود، پاک می‌شوند. "
                "برگرداندن: <code>/route @channel on</code>"
            )
        return Reply(("▶️ " if on else "⏸ ") + text)

    async def update(self, ref: ChatRef, field: str, value: str, admin_id: int) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            found = await self._find(repos, ref)
            if isinstance(found, str):
                return Reply(found)
            route, channel, code = found
            try:
                if field == "scenes":
                    route.scenes = list(parse_scenes(value, self._cfg.languages.codes))
                elif field == "categories":
                    parsed = parse_categories(value)
                    route.categories = list(parsed) if parsed else None
                elif field == "breaking":
                    route.breaking = parse_switch(value)
                else:
                    route.min_importance = parse_importance(value)
            except RuleError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            route.since = now  # a changed rule never reaches back to earlier news
            route.updated_by = admin_id
            route.updated_at = now
            await repos.logs.add(
                "route_changed", now, chat_id=channel.chat_id, by=admin_id, field=field
            )
            text = await self._describe(repos, route, channel, code)
        return Reply(f"✅ {text}\n(از همین لحظه؛ خبرهای قبلی دوباره بررسی نمی‌شوند.)")

    async def show(self, ref: ChatRef) -> Reply:
        async with self._db.tx() as repos:
            found = await self._find(repos, ref)
            if isinstance(found, str):
                return Reply(found)
            route, channel, code = found
            return Reply(await self._describe(repos, route, channel, code))

    # ---------------------------------------------------------------- /routes
    async def listing(self) -> Reply:
        limit = self._cfg.pipeline.routing.list_limit
        async with self._db.tx() as repos:
            rows = await repos.routes.listing()
            if not rows:
                return Reply("هنوز کانال مسیری نیست.\n\n" + USAGE)
            counts = await repos.copies.counts()
            parts = []
            for route, channel, settings in rows[:limit]:
                code = self._cfg.languages.code(settings.default_language if settings else None)
                parts.append(self._summary(route, channel, code, counts))
            review = await repos.copies.recent(5, status=CopyStatus.REVIEW.value)
        lines = ["🔀 <b>کانال‌های مسیر</b>", *parts]
        if review:
            lines.append(
                f"⏳ {to_persian_digits(str(len(review)))} ترجمه منتظر تأیید است "
                "(کارت‌ها در همین گفتگو)."
            )
        lines.append("جزئیات: <code>/route @channel</code> · راهنما: <code>/route</code>")
        return Reply("\n\n".join(lines))

    # ---------------------------------------------------------------- helpers
    async def _find(self, repos: Repos, ref: ChatRef) -> tuple[Route, Channel, str] | str:
        channel = (
            await repos.channels.by_chat_id(ref.chat_id)
            if ref.chat_id is not None
            else await repos.channels.by_username(ref.username or "")
        )
        route = await repos.routes.for_channel(channel.id) if channel is not None else None
        if channel is None or route is None:
            return (
                f"{esc(str(ref))} کانال مسیر نیست. اضافه کردن: "
                f"<code>/route add {esc(str(ref))}</code>"
            )
        settings = await repos.channels.destination_settings(channel.id)
        code = self._cfg.languages.code(settings.default_language if settings else None)
        return route, channel, code

    async def _describe(self, repos: Repos, route: Route, channel: Channel, code: str) -> str:
        counts = await repos.copies.counts()
        return self._summary(route, channel, code, counts, full=True)

    def _summary(
        self,
        route: Route,
        channel: Channel,
        code: str,
        counts: dict[tuple[int, str], int],
        *,
        full: bool = False,
    ) -> str:
        languages = self._cfg.languages
        state = "روشن ✅" if route.active else "خاموش ⏸"
        main = " · کانال اصلی زبانش" if channel.active else ""
        scenes = "، ".join(esc(languages.describe(s)) for s in route.scenes or [code])
        lines = [
            f"<b>{esc(channel_label(channel))}</b> — زبان {esc(languages.describe(code))} — "
            f"{state}{main}",
            f"• صحنه‌ها: {scenes}",
            f"• شرط: {self._conditions(route)}",
        ]
        if full:
            lines.append(f"• از: {esc(_moment(route.since))} (خبرهای قبل از آن نه)")
        made = {s: n for (r, s), n in counts.items() if r == route.id}
        if made:
            lines.append(
                "• نسخه‌ها: "
                + " · ".join(
                    f"{to_persian_digits(str(n))} {STATUS_FA.get(s, s)}"
                    for s, n in sorted(made.items(), key=lambda kv: -kv[1])
                )
            )
        return "\n".join(lines)

    @staticmethod
    def _conditions(route: Route) -> str:
        parts = []
        if route.categories:
            names = "، ".join(CATEGORY_FA.get(c, c) for c in route.categories)
            parts.append(f"دسته‌ها: {esc(names)}")
        if route.breaking:
            parts.append("خبر فوری 🚨")
        if route.min_importance is not None:
            parts.append(f"اهمیت ≥ {to_persian_digits(str(route.min_importance))}")
        if not parts:
            return "همهٔ خبرهای این صحنه‌ها"
        return "یکی از: " + " · ".join(parts)

    def _unknown_language(self, language: str) -> str:
        codes = "، ".join(self._cfg.languages.codes)
        return f"❌ زبان ناشناخته: {esc(language)} — زبان‌های تنظیم‌شده: {codes}"


def _ref_text(channel: Channel) -> str:
    return f"@{channel.username}" if channel.username else str(channel.chat_id)


def _moment(value: datetime) -> str:
    return to_persian_digits(value.strftime("%Y-%m-%d %H:%M UTC"))
