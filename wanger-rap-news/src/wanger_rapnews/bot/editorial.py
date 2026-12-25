"""Phase 5 admin commands (spec §8, §11; docs/DECISIONS.md D-42 … D-46):

- ``/review [category level]`` — the review level of each category (automatic, semi, manual)
- ``/correct <id> edit|delete|<text>`` and ``/corrections`` — the correction system
- ``/daily [preview|send] [language]`` — the daily brief of a channel
- ``/weekly [send]`` — the weekly report; ``/analytics [days]``; ``/sourcehealth``

Every input is validated here; replies are in Persian (dynamic values escaped).
"""

from __future__ import annotations

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import Reply
from wanger_rapnews.bot.parsing import chat_ref
from wanger_rapnews.channel_settings import SettingError, parse_language
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.chatref import ChatRef
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import to_persian_digits
from wanger_rapnews.enums import SENSITIVE_CATEGORIES, Category, ReviewLevel
from wanger_rapnews.observability.reports import ReportService, fa
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.review_levels import (
    DEFAULT,
    REVIEW_LEVELS_KEY,
    configured_levels,
    parse_level,
)
from wanger_rapnews.publishing.corrections import CorrectionService
from wanger_rapnews.publishing.daily import DAILY_DONE_KEY, DailyBriefService
from wanger_rapnews.storage.db import Database

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

#: the level's name in Persian too (an admin may type either)
_LEVEL_WORDS = {
    "خودکار": ReviewLevel.AUTOMATIC,
    "نیمه‌خودکار": ReviewLevel.SEMI,
    "نیمه خودکار": ReviewLevel.SEMI,
    "دستی": ReviewLevel.MANUAL,
    "auto": ReviewLevel.AUTOMATIC,
    "semi-automatic": ReviewLevel.SEMI,
}

REVIEW_USAGE = (
    "تغییر: <code>/review &lt;دسته&gt; automatic|semi|manual</code> — مثل "
    "<code>/review diss semi</code> · پیش‌فرض همه: <code>/review default manual</code> · "
    "برگرداندن به pipeline.yaml: <code>/review diss reset</code>"
)
DAILY_USAGE = (
    "<code>/daily [preview|send] [زبان | @کانال]</code> — پیش‌نمایش یا فرستادن گزارش امروز "
    "(مثل <code>/daily preview ru</code>؛ کانال مسیر: <code>/daily @channel</code>)"
)


def _level_of(raw: str) -> ReviewLevel | None:
    return parse_level(raw) or _LEVEL_WORDS.get(raw.strip())


class EditorialAdmin:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        corrections: CorrectionService,
        daily: DailyBriefService,
        reports: ReportService,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._corrections = corrections
        self._daily = daily
        self._reports = reports

    # ---------------------------------------------------------------- /review (D-42)
    async def review(self, args: str, admin_id: int) -> Reply:
        words = args.strip().lower().split()
        if not words:
            return Reply(await self.levels_text())
        if len(words) != 2:
            return Reply(REVIEW_USAGE)
        name, value = words
        known = {c.value for c in Category}
        if name != DEFAULT and name not in known:
            return Reply(
                f"❌ دستهٔ «{esc(name)}» نیست. دسته‌ها: "
                + "، ".join(f"<code>{c.value}</code>" for c in Category)
            )
        now = self._clock.now()
        async with self._db.tx() as repos:
            changes = dict(await repos.settings.get(REVIEW_LEVELS_KEY, {}) or {})
            if value == "reset":
                changes.pop(name, None)
                stored: str | None = None
            else:
                level = _level_of(value)
                if level is None:
                    return Reply("❌ سطح یکی از این‌هاست: automatic، semi، manual")
                if (
                    name != DEFAULT
                    and Category(name) in SENSITIVE_CATEGORIES
                    and level is not ReviewLevel.MANUAL
                ):
                    return Reply(
                        f"🔒 دستهٔ «{texts.CATEGORY_FA.get(name, name)}» خبر حساس است و "
                        "همیشه بازبینی دستی دارد (قانون طلایی ۸)."
                    )
                changes[name] = level.value
                stored = level.value
            await repos.settings.set(REVIEW_LEVELS_KEY, changes, now)
            await repos.logs.add(
                "review_level", now, category=name, review_level=stored, by=admin_id
            )
        return Reply(await self.levels_text())

    async def levels_text(self) -> str:
        cfg = self._cfg.pipeline.review
        async with self._db.tx() as repos:
            changes = dict(await repos.settings.get(REVIEW_LEVELS_KEY, {}) or {})
        default, levels = configured_levels(cfg, changes)
        lines = [
            "<b>🕵️ سطح بازبینی دسته‌ها</b>",
            f"پیش‌فرض: <b>{texts.LEVEL_FA[default.value]}</b>"
            + (" ✍️" if DEFAULT in changes else ""),
        ]
        for category in Category:
            level = levels[category.value]
            if category in SENSITIVE_CATEGORIES:
                mark = " 🔒"
            elif category.value in changes:
                mark = " ✍️"
            else:
                mark = ""
            if level is default and not mark:
                continue  # only the categories that differ from the default
            lines.append(
                f"• {texts.CATEGORY_FA.get(category.value, category.value)} "
                f"(<code>{category.value}</code>): {texts.LEVEL_FA[level.value]}{mark}"
            )
        lines.append(f"دسته‌های دیگر: {texts.LEVEL_FA[default.value]}")
        lines += [
            "",
            "خودکار: اگر دلیل دیگری نباشد، فوراً منتشر می‌شود · نیمه‌خودکار: کارت برای ادمین‌ها "
            f"می‌آید و اگر تا {fa(cfg.semi_delay_minutes)} دقیقه کسی رد نکند، منتشر می‌شود · "
            "دستی: منتظر ✅ ادمین",
            "خبری با چند دسته سخت‌گیرانه‌ترین سطح را می‌گیرد؛ خبر حساس، امتیاز کم و بقیهٔ "
            "دلیل‌ها در هر سطحی منتظر ادمین می‌مانند. 🔒 همیشه دستی (قانون طلایی ۸) · ✍️ "
            "تغییرداده‌شده با /review",
            REVIEW_USAGE,
        ]
        return "\n".join(lines)

    # ---------------------------------------------------------------- /correct (D-43)
    async def correct(self, args: str, admin_id: int) -> Reply:
        return Reply(await self._corrections.correct(args, admin_id))

    async def corrections(self) -> Reply:
        return Reply(await self._corrections.list_text())

    # ---------------------------------------------------------------- /daily (D-44)
    async def daily(self, args: str) -> Reply:
        action = "preview"
        language: str | None = None
        chat: ChatRef | None = None
        for word in args.strip().lower().split():
            if word in ("preview", "send", "status"):
                action = word
                continue
            if word.startswith(("@", "-100", "https://t.me/", "t.me/")):  # D-60
                ref = chat_ref(word)
                if isinstance(ref, str):
                    return Reply(f"❌ {ref}\n{DAILY_USAGE}")
                chat = ref
                continue
            try:
                language = parse_language(word, self._cfg.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}\n{DAILY_USAGE}")
        if action == "status":
            return Reply(await self._daily_status())
        if action == "send":
            outcome = await self._daily.send_now(language, chat)
            replies = {
                "sent": "✅ گزارش امروز در کانال منتشر شد.",
                "already": "گزارش امروز این کانال قبلاً منتشر شده است (هر روز فقط یک بار).",
                "busy": "تلگرام الان اجازهٔ ارسال نداد؛ چند لحظهٔ دیگر دوباره بفرستید.",
                "paused": "انتشار متوقف است (/resume).",
                "no_destination": "این زبان هنوز کانال مقصد ندارد.",
                "no_route": "این کانال قاعدهٔ مسیر فعالی ندارد (/routes).",
                "uncertain": "گزارش فرستاده شد ولی پاسخ تلگرام معلوم نیست؛ کانال را نگاه کنید.",
            }
            if outcome.startswith("skipped:"):
                count = to_persian_digits(outcome.split(":", 1)[1])
                return Reply(
                    f"امروز فقط {count} خبر هست (کمتر از "
                    f"{fa(self._cfg.pipeline.daily.min_items)})؛ گزارش فرستاده نشد."
                )
            return Reply(replies.get(outcome, f"❌ گزارش فرستاده نشد ({esc(outcome)})."))
        brief = await self._daily.preview(language, chat)
        if isinstance(brief, str):
            return Reply(brief)
        label = self._cfg.languages.describe(brief.language)
        if chat is not None:  # D-60
            label = f"{self._daily_ref(chat)} ({label})"
        if brief.text is None:
            return Reply(
                f"گزارش امروز کانال {esc(label)} فقط {fa(brief.items)} خبر دارد (کمتر از "
                f"{fa(self._cfg.pipeline.daily.min_items)})؛ فرستاده نمی‌شود.\n{DAILY_USAGE}"
            )
        return Reply(
            f"<b>پیش‌نمایش گزارش روزانهٔ کانال {esc(label)}</b> ({fa(brief.items)} خبر) — "
            f"ارسال: <code>/daily send {esc(self._daily_ref(chat) or brief.language)}</code>"
            f"\n\n{brief.text}"
        )

    @staticmethod
    def _daily_ref(chat: ChatRef | None) -> str | None:
        if chat is None:
            return None
        return f"@{chat.username}" if chat.username else str(chat.chat_id)

    async def _daily_status(self) -> str:
        cfg = self._cfg.pipeline.daily
        async with self._db.tx() as repos:
            done = dict(await repos.settings.get(DAILY_DONE_KEY, {}) or {})
        lines = [
            f"<b>🎤 گزارش روزانه</b> — هر روز ساعت {to_persian_digits(cfg.time)} (به وقت هر "
            f"کانال) · {texts.on_off(cfg.enabled)}",
        ]
        for chat, day in sorted(done.items()):
            lines.append(f"• کانال <code>{esc(chat)}</code>: آخرین تصمیم برای {esc(str(day))}")
        lines.append(DAILY_USAGE)
        return "\n".join(lines)

    # ---------------------------------------------------------------- reports (D-45, D-46)
    async def weekly(self, args: str) -> Reply:
        if args.strip().lower() == "send":
            sent = await self._reports.send_weekly()
            return Reply(f"✅ گزارش هفتگی برای ادمین‌ها فرستاده شد ({fa(sent)} پیام).")
        return Reply(await self._reports.weekly_text())

    async def analytics(self, args: str) -> Reply:
        raw = args.strip().translate(_DIGITS)
        days: int | None = None
        if raw:
            if not raw.isdigit():
                return Reply("تعداد روزها را با عدد بنویسید: <code>/analytics 30</code>")
            days = int(raw)
        return Reply(await self._reports.analytics_text(days))

    async def source_health(self) -> Reply:
        return Reply(await self._reports.source_health_text())
