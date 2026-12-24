"""Mandatory membership: at most ten channels, managed only by the owner in private chat.

A user is asked to join before searching or saving; reading what we store and deleting it never
needs a membership. If Telegram does not tell us (the bot is no longer an admin of a channel), that
channel is not demanded: our mistake must not lock people out. The owner sees it in /channels.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from wanger_study.config.models import AppConfig
from wanger_study.core.chatref import ChatRef, ChatRefError
from wanger_study.core.telegram.client import TelegramError
from wanger_study.core.telegram_html import esc, link
from wanger_study.core.text import to_ascii_digits, to_persian_digits
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import RequiredChannel, User
from wanger_study.ports import BotApi
from wanger_study.services.context import RunContext

MAX_CHANNELS = 10
_INVITE = re.compile(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]{4,64}")
_NOT_A_MEMBER = ("user not found", "participant_id_invalid", "user_not_participant")
USAGE = (
    "ربات را در کانال ادمین کنید، بعد بنویسید:\n"
    "/addchannel @name\n"
    "یا برای کانال خصوصی: /addchannel -100… https://t.me/+…"
)


def _is_member(member: Any) -> bool:
    status = str(member.get("status", ""))
    if status == "restricted":
        return bool(member.get("is_member"))
    return status in ("creator", "administrator", "member")


class MembershipService:
    def __init__(self, config: AppConfig) -> None:
        self._cache = timedelta(minutes=config.pipeline.users.membership_cache_minutes)

    async def missing(
        self, repos: Repositories, ctx: RunContext, user: User, *, fresh: bool = False
    ) -> list[RequiredChannel]:
        """The channels this user still has to join."""
        now = ctx.now()
        channels = await repos.required.all()
        if not channels or user.id in ctx.admin_ids or ctx.bot is None:
            return []
        if not fresh and user.member_until is not None and user.member_until > now:
            return []
        out = [c for c in channels if await self._joined(repos, ctx, c, user.id) is False]
        user.member_until = None if out else now + self._cache
        return out

    async def _joined(
        self, repos: Repositories, ctx: RunContext, channel: RequiredChannel, user_id: int
    ) -> bool | None:
        assert ctx.bot is not None
        payload = {"chat_id": ChatRef.parse(channel.chat).api_value, "user_id": user_id}
        try:
            return _is_member(await ctx.bot.call("getChatMember", payload, idempotent=True))
        except TelegramError as exc:
            if any(sign in exc.description.lower() for sign in _NOT_A_MEMBER):
                return False
            await ctx.event(
                repos,
                "warning",
                "required_channel_unreadable",
                channel=channel.chat,
                error=exc.description[:200],
            )
            return None

    # ---------------------------------------------------------------- the owner's commands
    async def add(self, repos: Repositories, ctx: RunContext, args: str) -> str:
        parts = args.split()
        if not parts or ctx.bot is None:
            return USAGE
        channels = await repos.required.all()
        if len(channels) >= MAX_CHANNELS:
            return f"حداکثر {to_persian_digits(str(MAX_CHANNELS))} کانال. اول یکی را حذف کنید."
        try:
            ref = ChatRef.parse(parts[0])
        except ChatRefError:
            return USAGE
        problem, chat = await self._inspect(ctx.bot, ref)
        if problem:
            return problem
        username = chat.get("username")
        given = parts[1] if len(parts) > 1 else None
        if given is not None and not _INVITE.fullmatch(given):
            return "لینک باید با https://t.me/ شروع شود.\n" + USAGE
        url = f"https://t.me/{username}" if username else given or chat.get("invite_link")
        if not url:
            return "کانال خصوصی لینک دعوت می‌خواهد.\n" + USAGE
        key = str(chat["id"])  # a username can change hands, the id cannot
        if any(c.chat == key for c in channels):
            return "این کانال از قبل در فهرست است."
        title = str(chat.get("title") or key)[:120]
        await repos.required.add(
            RequiredChannel(chat=key, title=title, url=url, created_at=ctx.now())
        )
        await repos.commit()
        return f"✅ عضویت در «{esc(title)}» برای بخش کاربران اجباری شد. فهرست: /channels"

    async def _inspect(self, bot: BotApi, ref: ChatRef) -> tuple[str, dict[str, Any]]:
        """("", chat) when the bot can see who is a member, else (what is wrong, {})."""
        try:
            chat = await bot.call("getChat", {"chat_id": ref.api_value}, idempotent=True)
            me = await bot.call("getMe", idempotent=True)
            payload = {"chat_id": ref.api_value, "user_id": int(me["id"])}
            member = await bot.call("getChatMember", payload, idempotent=True)
        except TelegramError as exc:
            return f"کانال دیده نشد: {esc(exc.description[:150])}\n{USAGE}", {}
        if chat.get("type") not in ("channel", "supergroup"):
            return "فقط کانال یا گروه.", {}
        if member.get("status") not in ("administrator", "creator"):
            return "ربات در آن کانال ادمین نیست و نمی‌تواند عضویت را ببیند.\n" + USAGE, {}
        return "", chat

    async def remove(self, repos: Repositories, args: str) -> str:
        channels = await repos.required.all()
        first = to_ascii_digits(args.split()[0]) if args.split() else ""
        if not first.isdecimal() or not 1 <= int(first) <= len(channels):
            return "شمارهٔ کانال در فهرست لازم است: /removechannel N\n" + self._list(channels, {})
        channel = channels[int(first) - 1]
        await repos.required.delete(channel)
        await repos.commit()
        return f"«{esc(channel.title)}» از فهرست حذف شد."

    async def show(self, repos: Repositories, ctx: RunContext) -> str:
        channels = await repos.required.all()
        problems = {}
        if ctx.bot is not None:
            for channel in channels:
                problem, _ = await self._inspect(ctx.bot, ChatRef.parse(channel.chat))
                if problem:
                    problems[channel.id] = "🔴 ربات عضوها را نمی‌بیند؛ عضویت بررسی نمی‌شود"
        return self._list(channels, problems) + "\n\n" + USAGE + "\nحذف: /removechannel N"

    @staticmethod
    def _list(channels: list[RequiredChannel], problems: dict[int, str]) -> str:
        if not channels:
            return "عضویت اجباری خاموش است (کانالی در فهرست نیست)."
        lines = ["📣 <b>کانال‌های اجباری</b>"]
        for i, channel in enumerate(channels, 1):
            note = f" — {problems[channel.id]}" if channel.id in problems else ""
            lines.append(f"{to_persian_digits(str(i))}. {link(channel.url, channel.title)}{note}")
        return "\n".join(lines)
