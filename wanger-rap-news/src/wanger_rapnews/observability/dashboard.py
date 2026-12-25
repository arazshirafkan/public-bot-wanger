"""The web dashboard's pages as data (Phase 6, docs/DECISIONS.md D-49). Read only: every value
comes from the database through ``repos`` (``storage/repositories_dashboard.py`` and the reports'
queries); nothing is written, nothing is sent. No secret ever reaches a page: the health snapshot
is the one ``GET /health`` shows, texts are the news as published and the admins' own notes. The
HTTP side (login, cookies, headers, templates) is ``api/dashboard.py``."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_rapnews import PHASE, __version__
from wanger_rapnews.bot.routes import STATUS_FA as COPY_STATUS_FA
from wanger_rapnews.bot.texts import REASON_FA, STATUS_FA
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.text import to_persian_digits
from wanger_rapnews.enums import CopyStatus
from wanger_rapnews.observability.metrics import StatsService
from wanger_rapnews.observability.reports import ReportService
from wanger_rapnews.ports import Clock
from wanger_rapnews.publishing.compose import status_label
from wanger_rapnews.publishing.fit import visible_text
from wanger_rapnews.publishing.routing import channel_label
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Channel, TelegramPost
from wanger_rapnews.storage.repositories import short_id

PAGES = (
    ("", "نمای کلی"),
    ("news", "خبرها"),
    ("review", "بازبینی"),
    ("events", "رویدادها"),
    ("sources", "منابع"),
    ("corrections", "اصلاحیه‌ها"),
    ("routes", "مسیرها"),
)
KIND_FA = {
    "edit": "ویرایش",
    "delete": "حذف",
    "note": "یادداشت",
    "source_edit": "ویرایش منبع",
    "edit_fallback": "اصلاحیه (ویرایش نشد)",
}
EXCERPT = 140


@dataclass(frozen=True, slots=True)
class Cell:
    text: str
    #: only http(s) links; the template checks again (``safe_url``)
    href: str | None = None
    cls: str | None = None


@dataclass(frozen=True, slots=True)
class Table:
    title: str
    headers: list[str]
    rows: list[list[Cell]]
    empty: str = "چیزی نیست."
    note: str | None = None


@dataclass(slots=True)
class Page:
    title: str
    tables: list[Table] = field(default_factory=list)
    #: plain text blocks (a report as the bot sends it to admins, without its markup)
    texts: list[str] = field(default_factory=list)
    cards: list[tuple[str, str]] = field(default_factory=list)
    note: str | None = None


def excerpt(text: str | None, limit: int = EXCERPT) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def fa(value: int | float | str) -> str:
    return to_persian_digits(str(value))


#: D-61: failed dashboard logins, one ``settings`` row per address — under an HMAC of it, never
#: the address itself — holding ``[<unix seconds>, …]``
LOGIN_FAILURES_PREFIX = "dashboard.fail."


def _moments(value: Any) -> list[float]:
    """A stored failure list; anything else (a missing or broken row) is no failure."""
    if not isinstance(value, list):
        return []
    return [float(v) for v in value if isinstance(v, int | float) and not isinstance(v, bool)]


class DashboardData:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        stats: StatsService,
        reports: ReportService,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._stats = stats
        self._reports = reports

    # ---------------------------------------------------------------- D-61: the login lock
    async def login_failures(self, name: str) -> list[float]:
        async with self._db.tx() as repos:
            return _moments(await repos.settings.get(LOGIN_FAILURES_PREFIX + name))

    async def add_login_failure(
        self, name: str, keep: int, window: timedelta, limit: int
    ) -> list[float]:
        """One more failed login for this address, in one transaction (the row locked on
        PostgreSQL): its failures inside ``window``, at most ``keep``. Every address whose
        failures all left the window is forgotten, and at most ``limit`` addresses stay (the
        least recent go first). Returns this address's failures."""
        now = self._clock.now()
        cutoff = (now - window).timestamp()
        key = LOGIN_FAILURES_PREFIX + name
        async with self._db.tx() as repos:
            earlier = _moments(await repos.settings.get_for_update(key))
            moments = sorted([m for m in earlier if m > cutoff] + [now.timestamp()])[-keep:]
            await repos.settings.set(key, moments, now)
            await repos.settings.delete_older(LOGIN_FAILURES_PREFIX, now - window)
            await repos.settings.keep_newest(LOGIN_FAILURES_PREFIX, limit)
        return moments

    async def clear_login_failures(self, name: str) -> None:
        async with self._db.tx() as repos:
            await repos.settings.delete(LOGIN_FAILURES_PREFIX + name)

    @property
    def _limit(self) -> int:
        return self._cfg.pipeline.dashboard.page_size

    @property
    def zone(self) -> str:
        return self._cfg.languages.pack(None).timezone

    def when(self, moment: datetime | None) -> str:
        if moment is None:
            return "—"
        local = moment.astimezone(ZoneInfo(self.zone))
        return fa(local.strftime("%Y-%m-%d %H:%M"))

    def scene(self, raw: str | None) -> str | None:
        """A ``?scene=`` value: a configured language code, else no filter."""
        return raw if raw in self._cfg.languages.codes else None

    # ---------------------------------------------------------------- pages
    async def overview(self) -> Page:
        ok, health = await self._stats.health()
        now = self._clock.now()
        day = now - timedelta(hours=24)
        async with self._db.tx() as repos:
            posts = await repos.posts.status_counts(day)
            articles = await repos.articles.status_counts(day)
            jobs = await repos.jobs.counts()
            corrections = await repos.corrections.counts_since(now - timedelta(days=7))
            copies = await repos.copies.counts_since(day)
            sent = await repos.reports.sent_by_chat(day)
            usage = await repos.reports.ai_usage(day)
            chats = await repos.dashboard.channels(list(sent))
        beats = health.get("heartbeats") or {}
        cards = [
            ("نسخه", f"{__version__} (فاز {fa(PHASE)})"),
            ("وضعیت", "سالم ✅" if ok else "خطا ⛔️"),
            ("انتشار", "متوقف ⏸" if health.get("paused") else "روشن ▶️"),
            ("پایگاه داده", str(health.get("database", "—"))),
            ("Redis", str(health.get("redis", "—"))),
        ]
        cards.extend(
            (f"ضربان {role}", "—" if seconds is None else f"{fa(seconds)} ثانیه پیش")
            for role, seconds in sorted(beats.items())
        )
        tables = [
            Table(
                "پست‌های کانال‌ها در ۲۴ ساعت",
                ["وضعیت", "تعداد"],
                _counted(posts, STATUS_FA),
            ),
            Table("مقاله‌های سایت‌ها در ۲۴ ساعت", ["وضعیت", "تعداد"], _counted(articles, STATUS_FA)),
            Table(
                "پیام‌های فرستاده در ۲۴ ساعت",
                ["کانال", "نوع", "تعداد"],
                [
                    [Cell(_chat(chats, chat_id)), Cell(kind), Cell(fa(n))]
                    for chat_id, kinds in sorted(sent.items())
                    for kind, n in sorted(kinds.items())
                ],
            ),
            Table(
                "هوش مصنوعی در ۲۴ ساعت",
                ["عملیات", "فراخوانی", "ناموفق", "هزینه (USD)"],
                [
                    [Cell(op), Cell(fa(calls)), Cell(fa(failed)), Cell(fa(f"{cost:.4f}"))]
                    for op, (calls, failed, cost) in sorted(usage.items())
                ],
            ),
            Table(
                "صف کارها",
                ["وضعیت", "تعداد"],
                [[Cell(status), Cell(fa(n))] for status, n in sorted(jobs.items())],
            ),
            Table("اصلاحیه‌های ۷ روز", ["نوع", "تعداد"], _counted(corrections, KIND_FA)),
            Table(
                "نسخه‌های کانال‌های مسیر در ۲۴ ساعت",
                ["وضعیت", "تعداد"],
                _counted(copies, COPY_STATUS_FA),
            ),
        ]
        analytics = visible_text(await self._reports.analytics_text(7))
        return Page("نمای کلی", tables=tables, texts=[analytics], cards=cards)

    async def news(self, scene: str | None) -> Page:
        async with self._db.tx() as repos:
            posts = await repos.dashboard.recent_posts(self._limit, scene)
            articles = await repos.dashboard.recent_articles(self._limit, scene)
            mains = await repos.dashboard.main_messages(
                [p.id for p in posts], [a.id for a in articles]
            )
            chats = await repos.dashboard.channels(sorted({chat for chat, _ in mains.values()}))
        items: list[tuple[datetime, list[Cell]]] = []
        for post in posts:
            link = self._message_link(mains.get(post.id), chats) or _https(post.source_message_url)
            items.append((post.published_at or post.created_at, self._news_row(post, link)))
        for article in articles:
            link = self._message_link(mains.get(article.id), chats) or _https(article.url)
            items.append(
                (article.published_at or article.created_at, self._news_row(article, link))
            )
        items.sort(key=lambda pair: pair[0], reverse=True)
        table = Table(
            "آخرین خبرهای منتشرشده",
            ["زمان", "زبان", "منبع", "خبر", "📌", "شناسه"],
            [row for _, row in items[: self._limit]],
            empty="هنوز خبری منتشر نشده است.",
            note="«🚨» خبر فوری؛ خط‌خورده: پس‌گرفته. شناسه برای دستورهای ربات است (/post، /correct).",
        )
        return Page("خبرها", tables=[table])

    async def review(self) -> Page:
        async with self._db.tx() as repos:
            posts = await repos.dashboard.review_posts(self._limit)
            articles = await repos.dashboard.review_articles(self._limit)
            copies = await repos.copies.recent(self._limit, status=CopyStatus.REVIEW.value)
        rows = []
        for post in posts:
            what = "ویرایش منبع" if post.pending_edit else STATUS_FA.get(post.processing_status, "")
            reasons = (post.pending_edit or {}).get("reasons") or (post.review or {}).get("reasons")
            rows.append(
                [
                    Cell(self.when(post.created_at)),
                    Cell(f"@{post.chat_username}" if post.chat_username else str(post.chat_id)),
                    Cell(excerpt(post.text or post.caption)),
                    Cell(what),
                    Cell(_reasons(reasons)),
                    Cell(short_id(post.id), cls="code"),
                ]
            )
        for article in articles:
            rows.append(
                [
                    Cell(self.when(article.created_at)),
                    Cell(article.site_name or "—", href=_https(article.url)),
                    Cell(excerpt(article.title)),
                    Cell(STATUS_FA.get(article.status, article.status)),
                    Cell(_reasons((article.review or {}).get("reasons"))),
                    Cell(short_id(article.id), cls="code"),
                ]
            )
        tables = [
            Table(
                "منتظر تأیید",
                ["از", "منبع", "خبر", "چه چیز", "دلیل", "شناسه"],
                rows,
                empty="چیزی منتظر تأیید نیست.",
                note="تصمیم فقط در تلگرام: /approve یا /reject با همین شناسه، یا دکمه‌های کارت.",
            ),
            Table(
                "ترجمه‌های منتظر تأیید (کانال‌های مسیر)",
                ["از", "کانال", "زبان", "متن", "شمارهٔ کارت"],
                [
                    [
                        Cell(self.when(copy.created_at)),
                        Cell(channel_label(channel)),
                        Cell(copy.language),
                        Cell(excerpt(str((copy.draft or {}).get("text") or ""))),
                        Cell(fa(copy.id), cls="code"),
                    ]
                    for copy, channel in copies
                ],
                empty="ترجمه‌ای منتظر نیست.",
                note="دکمه‌های «✅ انتشار ترجمه» / «❌ رد» در کارت تلگرام.",
            ),
        ]
        return Page("بازبینی", tables=tables)

    async def events(self, scene: str | None) -> Page:
        async with self._db.tx() as repos:
            events = await repos.events.recent(scene, self._limit)
        rows = [
            [
                Cell(self.when(event.last_seen_at)),
                Cell(event.scene),
                Cell(("🚨 " if event.breaking_at else "") + excerpt(event.title)),
                Cell(status_label(event.verification, icons=True)),
                Cell("—" if event.importance is None else fa(event.importance)),
                Cell(f"{fa(event.member_count)} / {fa(event.origin_count)}"),
                Cell(fa(event.id), cls="code"),
            ]
            for event in events
        ]
        table = Table(
            "رویدادهای باز",
            ["آخرین خبر", "زبان", "عنوان", "📌", "اهمیت", "خبر / منبع مستقل", "شناسه"],
            rows,
            empty="رویدادی نیست.",
            note="جزئیات: /event <شناسه> در ربات.",
        )
        return Page("رویدادها", tables=[table])

    async def sources(self) -> Page:
        text = visible_text(await self._reports.source_health_text())
        return Page("منابع", texts=[text])

    async def corrections(self) -> Page:
        async with self._db.tx() as repos:
            rows = await repos.corrections.recent(self._limit)
        table = Table(
            "آخرین اصلاحیه‌ها",
            ["زمان", "نوع", "وضعیت", "خبر", "متن", "ادمین", "خطا"],
            [
                [
                    Cell(self.when(row.created_at)),
                    Cell(KIND_FA.get(row.kind, row.kind)),
                    Cell(row.status),
                    Cell(_item_id(row.telegram_post_id or row.article_id), cls="code"),
                    Cell(excerpt(row.text)),
                    Cell("—" if row.admin_id is None else str(row.admin_id)),
                    Cell(excerpt(row.error, 80) if row.error else "—"),
                ]
                for row in rows
            ],
            empty="اصلاحیه‌ای نیست.",
        )
        return Page("اصلاحیه‌ها", tables=[table])

    async def routes(self) -> Page:
        languages = self._cfg.languages
        async with self._db.tx() as repos:
            listing = await repos.routes.listing()
            counts = await repos.copies.counts()
            recent = await repos.copies.recent(self._limit)
        routes = []
        for route, channel, settings in listing:
            code = languages.code(settings.default_language if settings else None)
            made = " · ".join(
                f"{fa(n)} {COPY_STATUS_FA.get(status, status)}"
                for (route_id, status), n in sorted(counts.items())
                if route_id == route.id
            )
            routes.append(
                [
                    Cell(channel_label(channel)),
                    Cell(languages.describe(code)),
                    Cell("روشن" if route.active else "خاموش"),
                    Cell("، ".join(route.scenes or [code])),
                    Cell(_conditions(route.categories, route.breaking, route.min_importance)),
                    Cell(self.when(route.since)),
                    Cell(made or "—"),
                ]
            )
        copies = [
            [
                Cell(self.when(copy.updated_at)),
                Cell(channel_label(channel)),
                Cell(copy.language + (" (ترجمه)" if copy.translated else "")),
                Cell(COPY_STATUS_FA.get(copy.status, copy.status)),
                Cell(copy.reason or "—"),
                Cell(_item_id(copy.telegram_post_id or copy.article_id), cls="code"),
            ]
            for copy, channel in recent
        ]
        tables = [
            Table(
                "کانال‌های مسیر",
                ["کانال", "زبان", "وضعیت", "صحنه‌ها", "شرط", "از", "نسخه‌ها"],
                routes,
                empty="کانال مسیری نیست (/route add در ربات).",
            ),
            Table(
                "آخرین نسخه‌ها",
                ["زمان", "کانال", "زبان", "وضعیت", "دلیل", "خبر"],
                copies,
                empty="نسخه‌ای ساخته نشده است.",
            ),
        ]
        return Page("مسیرها", tables=tables)

    # ---------------------------------------------------------------- helpers
    def _news_row(self, item: TelegramPost | Article, link: str | None) -> list[Cell]:
        if isinstance(item, TelegramPost):
            source = f"@{item.chat_username}" if item.chat_username else str(item.chat_id)
            text = excerpt(item.text or item.caption)
        else:
            source = item.site_name or "—"
            text = excerpt(item.title)
        cls = "withdrawn" if item.withdrawn_at else None
        return [
            Cell(self.when(item.published_at)),
            Cell(item.scene or "—"),
            Cell(source),
            Cell(("🚨 " if item.breaking_at else "") + text, href=link, cls=cls),
            Cell(status_label(item.verification, icons=True)),
            Cell(short_id(item.id), cls="code"),
        ]

    @staticmethod
    def _message_link(main: tuple[int, list[int]] | None, chats: dict[int, Channel]) -> str | None:
        if main is None or not main[1]:
            return None
        channel = chats.get(main[0])
        if channel is None or not channel.username:
            return None  # a private channel: no public link
        return f"https://t.me/{channel.username}/{main[1][0]}"


def _counted(counts: dict[str, int], labels: dict[str, str]) -> list[list[Cell]]:
    return [
        [Cell(labels.get(key, key)), Cell(fa(n))]
        for key, n in sorted(counts.items(), key=lambda kv: -kv[1])
    ]


def _chat(chats: dict[int, Channel], chat_id: int) -> str:
    channel = chats.get(chat_id)
    return channel_label(channel) if channel is not None else str(chat_id)


def _reasons(reasons: Any) -> str:
    if not isinstance(reasons, list) or not reasons:
        return "—"
    return "، ".join(REASON_FA.get(str(r), str(r)) for r in reasons[:4])


def _item_id(value: uuid.UUID | None) -> str:
    return short_id(value) if value is not None else "—"


def _https(url: str | None) -> str | None:
    return url if url and url.startswith(("https://", "http://")) else None


def _conditions(categories: list[str] | None, breaking: bool, importance: int | None) -> str:
    parts = []
    if categories:
        parts.append("دسته‌ها: " + "، ".join(categories))
    if breaking:
        parts.append("خبر فوری")
    if importance is not None:
        parts.append(f"اهمیت ≥ {fa(importance)}")
    return " یا ".join(parts) if parts else "همهٔ خبرهای این صحنه‌ها"
