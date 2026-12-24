"""The private chat for everyone: search, saved opportunities, reminder days, deletion.

Every button carries its whole state, so nothing about what a user looks at is stored. Kept per
user: the numeric id, language, last use, membership check, saved opportunities, reminder days and
which messages were sent. A user's text is only compared with the words of config/*.yaml; it is
never stored after the answer, never logged, never sent to the AI.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from wanger_study.config.models import AppConfig, TermConfig
from wanger_study.core.telegram.client import TelegramError
from wanger_study.core.telegram.types import CallbackQuery, Message
from wanger_study.core.telegram_html import esc, split_html
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import User
from wanger_study.domain.search import ANY, Query, QueryReader, match
from wanger_study.formatting.users import Keyboard, Locale, button, detail, listing, rows_of
from wanger_study.services.calls import Call, CallService
from wanger_study.services.context import RunContext
from wanger_study.services.membership import MembershipService
from wanger_study.services.posts import PostBuilder
from wanger_study.services.publish import Target

USER_PREFIX = "u"
CALLS_CACHE = timedelta(seconds=60)
MAX_TEXT = 200
Screen = tuple[str, Keyboard]


class UserService:
    def __init__(
        self,
        config: AppConfig,
        calls: CallService,
        posts: PostBuilder,
        members: MembershipService,
        target: Target,
    ) -> None:
        self._cfg = config
        self._users = config.pipeline.users
        self._calls = calls
        self._posts = posts
        self._members = members
        self._target = target
        self._reader = QueryReader(config)
        self._locales = {
            code: Locale(code, language) for code, language in config.locales.languages.items()
        }
        self._cached: tuple[datetime, list[Call]] | None = None
        self._minute, self._used = 0, Counter[int]()

    @property
    def enabled(self) -> bool:
        return self._users.enabled

    def locale(self, code: str | None) -> Locale:
        """``fa``, or what Telegram calls the app's language (``en-US``)."""
        known = self._locales.get((code or "").lower()[:2])
        return known or self._locales[self._cfg.locales.default]

    def title(self, loc: Locale, call: Call) -> str:
        """The channel's Persian headline, or for other languages the source's own."""
        if loc.code == self._cfg.locales.default:
            return call.title
        original = self._posts.original_title(call.article)
        return original or loc("untitled", source=self._posts.source_name(call.article))

    # ---------------------------------------------------------------- entry points
    async def on_message(self, repos: Repositories, ctx: RunContext, message: Message) -> str:
        if message.from_user is None or message.chat.type != "private":
            return "ignored:not_private"
        user_id = message.from_user.id
        if self._flooding(user_id, ctx.now()):
            return "ignored:flood"
        text = message.body.strip()[:MAX_TEXT]
        command = text[1:].split()[0].split("@")[0].lower() if text[1:].split() else ""
        command = command if text.startswith("/") else ""
        user = await repos.users.get(user_id)
        app_language = message.from_user.language_code
        loc = self.locale(user.language if user else app_language)
        if command == "privacy":  # what we know about you, and its deletion: never behind a gate
            await self._show(ctx, user_id, self._privacy(loc))
            return "user:privacy"
        if command == "delete":
            await self._show(ctx, user_id, self._confirm_delete(loc))
            return "user:delete"
        user = await self._seen(repos, ctx, user_id, loc)
        if missing := await self._members.missing(repos, ctx, user):
            await self._show(ctx, user_id, self._join(loc, missing))
            return "user:join"
        screen = await self._command(repos, ctx, user, loc, command, text)
        await self._show(ctx, user_id, screen)
        return f"user:{command or 'text'}"[:64]

    async def _command(
        self, repos: Repositories, ctx: RunContext, user: User, loc: Locale, command: str, text: str
    ) -> Screen:
        if command == "search":
            return self._countries(loc)
        if command == "saved":
            return await self._saved(repos, ctx, user, loc)
        if command == "settings":
            return self._settings(user, loc)
        if command == "language":
            return self._languages(loc)
        if command or not text:
            return loc("welcome"), self._menu(loc)
        query = self._reader.read(text)
        if query is None:
            return loc("not_understood"), self._menu(loc)
        return await self._results(repos, ctx, loc, query, 0)

    async def on_callback(self, repos: Repositories, ctx: RunContext, query: CallbackQuery) -> str:
        user_id = query.from_user.id
        if self._flooding(user_id, ctx.now()):
            return "ignored:flood"
        _, action, *args = (query.data or "").split(":")
        user = await repos.users.get(user_id)
        loc = self.locale(user.language if user else query.from_user.language_code)
        toast = ""
        if action == "del":
            screen = self._confirm_delete(loc)
        elif action == "delyes":
            await repos.users.delete(user_id)
            screen = loc("deleted"), []
        elif action == "priv":
            screen = self._privacy(loc)
        else:
            user = await self._seen(repos, ctx, user_id, loc)
            joined = action == "joined"
            if missing := await self._members.missing(repos, ctx, user, fresh=joined):
                toast = loc("join_missing") if joined else ""
                screen = self._join(loc, missing)
                action = "join"
            else:
                toast, screen = await self._action(repos, ctx, user, loc, action, args)
        await self._answer(ctx, query.id, toast)
        await self._show(ctx, user_id, screen, query.message)
        return f"user:{action}"[:64]

    async def _action(
        self,
        repos: Repositories,
        ctx: RunContext,
        user: User,
        loc: Locale,
        action: str,
        args: list[str],
    ) -> tuple[str, Screen]:
        parts = [*args, "", "", "", "", ""]
        if action == "c":
            return "", self._countries(loc)
        if action == "l":
            return "", self._levels(loc, parts[0])
        if action == "f":
            return "", self._fields(loc, parts[0], parts[1])
        if action == "r":
            page = int(parts[3]) if parts[3].isdecimal() else 0
            return "", await self._results(repos, ctx, loc, Query(*parts[:3]), page)
        if action == "s":
            return "", await self._saved(repos, ctx, user, loc)
        if action == "set":
            return "", self._settings(user, loc)
        if action == "day":
            days = self._cfg.pipeline.reminders.days
            if parts[0].isdecimal() and int(parts[0]) in days:
                user.remind_days = sorted(set(user.remind_days) ^ {int(parts[0])}, reverse=True)
            return "", self._settings(user, loc)
        if action == "lang":
            if parts[0] in self._locales:
                user.language = parts[0]
                loc = self._locales[parts[0]]
                return "", (loc("welcome"), self._menu(loc))
            return "", self._languages(loc)
        if action in ("o", "add", "rm"):
            return await self._one(repos, ctx, user, loc, action, parts[0], args[1:])
        return "", (loc("menu"), self._menu(loc))

    # ---------------------------------------------------------------- screens
    def _menu(self, loc: Locale) -> Keyboard:
        return [
            [button(loc("btn_search"), "c"), button(loc("btn_saved"), "s")],
            [button(loc("btn_settings"), "set"), button(loc("btn_privacy"), "priv")],
            [button(f"🌐 {' / '.join(x.name for x in self._locales.values())}", "lang")],
        ]

    def _countries(self, loc: Locale) -> Screen:
        items = [button(loc.country(c), "l", c.id) for c in self._cfg.countries.active]
        rows = rows_of(items, 2)
        rows += [[button(loc("btn_any"), "l", ANY)], [button(loc("btn_menu"), "m")]]
        return loc("choose_country"), rows

    def _levels(self, loc: Locale, country: str) -> Screen:
        levels = [t for t in self._cfg.levels.levels if t.active]
        rows = rows_of([button(loc.level(t), "f", country, t.id) for t in levels], 2)
        rows += [[button(loc("btn_any"), "f", country, ANY)], [button(loc("btn_back"), "c")]]
        return loc("choose_level"), rows

    def _fields(self, loc: Locale, country: str, level: str) -> Screen:
        fields = [t for t in self._cfg.fields_of_study.fields if t.active]
        rows = rows_of([button(loc.field(t), "r", country, level, t.id, 0) for t in fields], 2)
        rows += [
            [button(loc("btn_any"), "r", country, level, ANY, 0)],
            [button(loc("btn_back"), "l", country)],
        ]
        return loc("choose_field"), rows

    async def _results(
        self, repos: Repositories, ctx: RunContext, loc: Locale, query: Query, page: int
    ) -> Screen:
        now = ctx.now()
        found = []
        for call in await self._open_calls(repos, now):
            a = call.article
            stated = match(query, a.countries, a.levels, a.fields)
            if stated is not None:
                due = next((d.date for d in call.open(now) if d.date), None)
                found.append((not stated, due is None, str(due), call))
        again = [button(loc("btn_new_search"), "c"), button(loc("btn_menu"), "m")]
        if not found:
            return loc("nothing"), [again]
        found.sort(key=lambda row: row[:3])
        size = self._users.page_size
        page = min(page, (len(found) - 1) // size)
        shown = found[page * size : (page + 1) * size]
        rows = [
            (page * size + i, self.title(loc, call), call.deadlines, unstated)
            for i, (unstated, _, _, call) in enumerate(shown, 1)
        ]
        head = loc("results", query=esc(self._describe(loc, query)), count=len(found))
        numbers = [
            button(loc.number(row[0]), "o", hit[3].article.id, *query.parts, page)
            for row, hit in zip(rows, shown, strict=True)
        ]
        turn = []
        if page:
            turn.append(button("◀️", "r", *query.parts, page - 1))
        if (page + 1) * size < len(found):
            turn.append(button("▶️", "r", *query.parts, page + 1))
        return listing(loc, head, rows, now), [numbers, *([turn] if turn else []), again]

    def _describe(self, loc: Locale, query: Query) -> str:
        country = self._cfg.countries.get(query.country)

        def term(terms: list[TermConfig], wanted: str) -> TermConfig | None:
            return next((t for t in terms if t.id == wanted), None)

        level = term(self._cfg.levels.levels, query.level)
        field = term(self._cfg.fields_of_study.fields, query.field)
        parts = [
            loc.country(country) if country else "",
            loc.level(level) if level else "",
            loc.field(field) if field else "",
        ]
        return " · ".join(p for p in parts if p) or loc("btn_any")

    async def _one(
        self,
        repos: Repositories,
        ctx: RunContext,
        user: User,
        loc: Locale,
        action: str,
        number: str,
        back: list[str],
    ) -> tuple[str, Screen]:
        now = ctx.now()
        calls = await self._open_calls(repos, now)
        call = next((c for c in calls if str(c.article.id) == number), None)
        if call is None:
            return "", (loc("gone"), self._menu(loc))
        toast = ""
        if action == "add":
            limit = self._users.max_saved
            if len(await repos.users.saved(user.id)) >= limit:
                toast = loc("saved_full", count=limit)
            else:
                await repos.users.save(user.id, call.key, call.deadlines.signature, now)
                toast = loc("saved_ok")
        elif action == "rm":
            await repos.users.unsave(user.id, call.key)
            toast = loc("unsaved_ok")
        saved = call.key in {row.call_key for row in await repos.users.saved(user.id)}
        rows: Keyboard = [
            [
                button(loc("btn_unsave"), "rm", number, *back)
                if saved
                else button(loc("btn_save"), "add", number, *back)
            ]
        ]
        if call.channel_url:
            rows.append([{"text": loc("btn_channel"), "url": call.channel_url}])
        rows.append(
            [
                button(loc("btn_back"), "r", *back)
                if len(back) == 4
                else button(loc("btn_saved"), "s"),
                button(loc("btn_menu"), "m"),
            ]
        )
        return toast, (await self._detail(repos, call, loc, now), rows)

    async def _detail(self, repos: Repositories, call: Call, loc: Locale, now: datetime) -> str:
        article = call.article
        if loc.code == self._cfg.locales.default:
            return await self._posts.of(repos, article, now, plain=True)
        countries = [c for c in self._cfg.countries.countries if c.id in article.countries]
        levels = [t for t in self._cfg.levels.levels if t.id in article.levels]
        return detail(
            loc,
            self.title(loc, call),
            [loc.country(c) for c in countries],
            [loc.level(t) for t in levels],
            self._posts.facts(article),
            call.deadlines,
            await self._posts.status_key(repos, article),
            self._posts.source_name(article),
            self._posts.link(article),
            now,
        )

    async def _saved(self, repos: Repositories, ctx: RunContext, user: User, loc: Locale) -> Screen:
        now = ctx.now()
        keys = {row.call_key for row in await repos.users.saved(user.id)}
        calls = [c for c in await self._open_calls(repos, now) if c.key in keys]
        calls.sort(key=lambda c: str(next((d.date for d in c.open(now)), "9")))
        if not calls:
            return loc("saved_none"), self._menu(loc)
        rows = [(i, self.title(loc, c), c.deadlines, False) for i, c in enumerate(calls, 1)]
        numbers = [button(loc.number(i), "o", c.article.id) for i, c in enumerate(calls, 1)]
        keyboard = [*rows_of(numbers, 5), [button(loc("btn_menu"), "m")]]
        return listing(loc, loc("saved_title"), rows, now), keyboard

    def _settings(self, user: User, loc: Locale) -> Screen:
        rows = [
            [
                button(
                    f"{'✅' if days in user.remind_days else '▫️'} {loc('day_option', days=days)}",
                    "day",
                    days,
                )
            ]
            for days in sorted(self._cfg.pipeline.reminders.days, reverse=True)
        ]
        return loc("settings"), [*rows, [button(loc("btn_menu"), "m")]]

    def _languages(self, loc: Locale) -> Screen:
        rows = [[button(x.name, "lang", code)] for code, x in self._locales.items()]
        return loc("choose_language"), [*rows, [button(loc("btn_menu"), "m")]]

    def _privacy(self, loc: Locale) -> Screen:
        return loc("privacy"), [[button(loc("btn_delete"), "del")], [button(loc("btn_menu"), "m")]]

    def _confirm_delete(self, loc: Locale) -> Screen:
        return loc("delete_confirm"), [
            [button(loc("btn_delete_yes"), "delyes")],
            [button(loc("btn_menu"), "m")],
        ]

    def _join(self, loc: Locale, channels: list[Any]) -> Screen:
        rows: Keyboard = [[{"text": f"📣 {c.title}", "url": c.url}] for c in channels]
        return loc("join"), [*rows, [button(loc("btn_joined"), "joined")]]

    # ---------------------------------------------------------------- plumbing
    async def _seen(self, repos: Repositories, ctx: RunContext, user_id: int, loc: Locale) -> User:
        return await repos.users.seen(
            user_id, loc.code, self._cfg.pipeline.reminders.days, ctx.now()
        )

    async def _open_calls(self, repos: Repositories, now: datetime) -> list[Call]:
        if self._cached is None or now - self._cached[0] >= CALLS_CACHE:
            self._cached = now, await self._calls.published(repos, self._target.key)
        return [c for c in self._cached[1] if c.available(now) and not c.disputed]

    def _flooding(self, user_id: int, now: datetime) -> bool:
        minute = int(now.timestamp() // 60)
        if minute != self._minute:
            self._minute, self._used = minute, Counter()
        self._used[user_id] += 1
        return self._used[user_id] > self._users.max_updates_per_minute

    @staticmethod
    async def _answer(ctx: RunContext, query_id: str, toast: str) -> None:
        if ctx.bot is None:
            return
        try:
            await ctx.bot.call(
                "answerCallbackQuery", {"callback_query_id": query_id, "text": toast[:190]}
            )
        except TelegramError:
            return  # too late; the screen itself still changes

    @staticmethod
    async def _show(
        ctx: RunContext, chat_id: int, screen: Screen, replace: Message | None = None
    ) -> None:
        """Change the message the button belongs to, or send a new one."""
        if ctx.bot is None:
            return
        text, keyboard = screen
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": split_html(text, 4000)[0],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"inline_keyboard": keyboard},
        }
        if replace is not None:
            try:
                await ctx.bot.call("editMessageText", {**payload, "message_id": replace.message_id})
                return
            except TelegramError as exc:
                if "not modified" in exc.description.lower():
                    return
        try:
            await ctx.bot.call("sendMessage", payload)
        except TelegramError:
            ctx.count("user_answer_not_sent")
