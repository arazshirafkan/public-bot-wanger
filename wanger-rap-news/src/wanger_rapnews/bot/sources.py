"""Public sources, terms and switches for the admins (Phase 2, spec §8, §11; docs/DECISIONS.md
D-15 … D-26): ``/sources``, ``/addsource``, ``/source``, ``/removesource``, ``/fetch``,
``/publish``, ``/terms``, ``/addterm``, ``/removeterm`` and ``/settings``.

Nothing here reads the web: every request is the collector's (scheduler role, D-22). ``/fetch``
makes a source due now and ``/publish <url>`` stores the link as a manual item whose page the
collector reads — both within one collector cycle (``sources.tick_seconds``). An internal or
malformed address is refused at once (``ssrf.precheck``); the SSRF guard still checks every
request. Every input is validated (spec §8), and replies are in Persian.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from wanger_rapnews.ai.service import AI_ENABLED_KEY, AIService
from wanger_rapnews.ai.terminology import TERMS_LANGUAGE, Entry, TermError, TerminologyService
from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import Reply
from wanger_rapnews.channel_settings import (
    SettingError,
    enum_value,
    int_value,
    parse_bool,
    parse_language,
)
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import clean_text, to_persian_digits, truncate
from wanger_rapnews.destinations import destination_for
from wanger_rapnews.enums import (
    ArticleOrigin,
    ArticleStatus,
    Mode,
    Reliability,
    SourceKind,
    SourceScope,
)
from wanger_rapnews.intelligence.rap import BREAKING_ENABLED_KEY
from wanger_rapnews.observability.reports import WEEKLY_ENABLED_KEY
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.articles import enqueue_article
from wanger_rapnews.publishing.daily import DAILY_ENABLED_KEY
from wanger_rapnews.sources.articles import canonical, policy_of, site_of
from wanger_rapnews.sources.collector import SOURCES_ENABLED_KEY
from wanger_rapnews.sources.ssrf import precheck
from wanger_rapnews.sources.web import link_pattern_problem
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Source
from wanger_rapnews.storage.repositories import Repos, short_id

KIND_FA = {SourceKind.RSS.value: "RSS/Atom", SourceKind.WEB.value: "صفحهٔ وب"}
SCOPE_FA = {
    SourceScope.DEDICATED.value: "فقط رپِ کانال (بدون فیلتر ارتباط)",
    SourceScope.MIXED.value: "موضوع‌های مختلف (فیلتر ارتباط)",
}
PRECHECK_FA = {
    "malformed": "لینک معتبر نیست.",
    "scheme": "فقط لینک http یا https پذیرفته می‌شود.",
    "credentials": "لینک نباید نام کاربری یا رمز داشته باشد.",
    "host": "لینک نام سایت ندارد.",
    "port": "درگاه این لینک مجاز نیست (فقط درگاه‌های معمول وب).",
    "internal": (
        "این نشانی عمومی نیست (شبکهٔ داخلی، localhost یا IP خصوصی)؛ ربات فقط سایت‌های "
        "عمومی را می‌خواند."
    ),
}
#: ``/source <id> <key> <value>``: the keys and the column each one sets
SOURCE_KEYS = {
    "name": "name",
    "reliability": "reliability",
    "priority": "priority",
    "scope": "scope",
    "mode": "mode",
    "review": "require_review",
    "interval": "fetch_interval_minutes",
    "language": "language",
    "scene": "scene",
    "terms": "terms_ok",
    "pattern": "link_pattern",
    "active": "active",
}
_WRITING_LANGUAGE = re.compile(r"^[a-z]{2,3}$")
_CLEARS = frozenset({"auto", "none", "off", "-", "خودکار", "هیچ"})
MAX_NAME = 100
MAX_PATTERN = 300
PATTERN_HELP = (
    "الگو بخشی از لینک خبرهای سایت است: * یعنی هر چیزی و # یعنی یک عدد، مثل /news/# — "
    "برای برداشتن: off"
)
PATTERN_FA = {
    "empty": "الگو باید بخشی از لینک را داشته باشد، نه فقط *.",
    "space": "الگو فاصله ندارد (لینک‌ها فاصله ندارند).",
    "digit_after_hash": "بعد از # رقم ننویسید: # خودش همهٔ رقم‌های پشت سر هم را می‌گیرد.",
}
MAX_URL = 2048


@dataclass(frozen=True, slots=True)
class AddRequest:
    """``/addsource <url> [web] [language] [name…]``, parsed by ``parse_add``."""

    url: str
    kind: SourceKind
    scene: str | None
    name: str | None


def parse_add(args: str, languages: list[str]) -> AddRequest | str:
    """The link first; then, in any order before the name, ``web`` / ``rss`` and a channel
    language (``ru``); the rest is the name. A Persian error otherwise."""
    words = args.split()
    if not words:
        return (
            "لینک منبع را بنویسید: <code>/addsource https://site.example/feed.xml [web] "
            "[زبان] [نام]</code>"
        )
    url, rest = words[0], words[1:]
    kind, scene = SourceKind.RSS, None
    while rest and rest[0].lower() in ("web", "rss", *languages):
        word = rest.pop(0).lower()
        if word in ("web", "rss"):
            kind = SourceKind(word)
        else:
            scene = word
    name = " ".join(rest) or None
    return AddRequest(url=url, kind=kind, scene=scene, name=name)


def _ago(now: datetime, then: datetime | None) -> str:
    if then is None:
        return "هرگز"
    seconds = (now - then).total_seconds()
    if seconds < 60:
        return "همین الان"
    if seconds < 3600:
        return f"{to_persian_digits(str(int(seconds // 60)))} دقیقه پیش"
    if seconds < 86400 * 2:
        return f"{to_persian_digits(str(int(seconds // 3600)))} ساعت پیش"
    return f"{to_persian_digits(str(int(seconds // 86400)))} روز پیش"


def _digits(value: int) -> str:
    return to_persian_digits(str(value))


def _digits_text(value: str) -> str:
    return to_persian_digits(value)


class SourceAdmin:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        terms: TerminologyService,
        ai: AIService,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._terms = terms
        self._ai = ai
        self._policy = policy_of(cfg.pipeline.sources.url_policy)

    # ---------------------------------------------------------------- helpers
    def _describe(self, language: str | None) -> str:
        return self._cfg.languages.describe(language)

    def _check_url(self, raw: str) -> tuple[str, str] | str:
        """(the URL as given, its duplicate key) or a Persian error."""
        url = raw.strip()
        if len(url) > MAX_URL:
            return "لینک خیلی بلند است."
        why = precheck(url, self._cfg.pipeline.sources.http.allowed_ports)
        if why is not None:
            return PRECHECK_FA.get(why, PRECHECK_FA["malformed"])
        found = canonical(url, self._policy)
        if found is None:
            return PRECHECK_FA["malformed"]
        return url, found[1]

    async def _no_channel(
        self, repos: Repos, scene: str, what: str = "این منبع خوانده نمی‌شود"
    ) -> str | None:
        if await destination_for(repos, self._cfg, scene) is not None:
            return None
        return (
            f"⚠️ هنوز کانال مقصدی برای زبان {esc(self._describe(scene))} تعیین نشده؛ تا آن "
            f"موقع {what}. <code>/setdestination @channel {scene}</code>"
        )

    def _state(self, source: Source) -> str:
        if not source.active:
            return "⛔️"
        if source.kind == SourceKind.WEB.value and not source.terms_ok:
            return "⏸"
        if source.consecutive_failures:
            return "⚠️"
        return "✅"

    # ---------------------------------------------------------------- /sources
    async def list_sources(self) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            sources = await repos.sources.all()
            enabled = bool(await repos.settings.get(SOURCES_ENABLED_KEY, True))
        if not sources:
            return Reply(
                "هنوز منبع عمومی (سایت یا RSS) ثبت نشده.\n"
                "افزودن: <code>/addsource https://site.example/feed.xml [زبان] [نام]</code>\n"
                "کانال‌های تلگرامِ منبع: /sourceschannels"
            )
        lines = ["<b>🌐 منابع عمومی</b> (سایت‌ها و RSS)"]
        if not enabled:
            lines.append("⏸ خواندن منابع خاموش است: /settings sources on")
        for source in sorted(sources, key=lambda s: (not s.active, -s.priority, s.id)):
            reliability = Reliability(source.reliability).label_fa
            lines.append(
                f"{self._state(source)} <code>{source.id}</code> {esc(source.name)} — "
                f"{KIND_FA.get(source.kind, source.kind)} · "
                f"{esc(self._describe(source.scene))} · اعتبار {esc(reliability)} · "
                f"اولویت {_digits(source.priority)}"
            )
            detail = [esc(site_of(source.url) or source.url)]
            detail.append(f"آخرین خواندن موفق: {_ago(now, source.last_success_at)}")
            if source.consecutive_failures:
                detail.append(f"خطای پیاپی: {_digits(source.consecutive_failures)}")
            if source.kind == SourceKind.WEB.value and not source.terms_ok:
                detail.append(f"منتظر تأیید شرایط سایت: /source {source.id} terms on")
            lines.append("   " + " · ".join(detail))
        lines.append("\nجزئیات و تنظیم: /source &lt;id&gt; · خواندن فوری: /fetch &lt;id&gt;")
        lines.append("کانال‌های تلگرامِ منبع: /sourceschannels")
        return Reply("\n".join(lines))

    # ---------------------------------------------------------------- /addsource
    async def add_source(self, args: str, admin_id: int) -> Reply:
        request = parse_add(args, self._cfg.languages.codes)
        if isinstance(request, str):
            return Reply(request)
        checked = self._check_url(request.url)
        if isinstance(checked, str):
            return Reply(f"❌ {checked}")
        url, key = checked
        name = clean_text(request.name or site_of(url) or url).replace("\n", " ")[:MAX_NAME]
        scene = request.scene or self._cfg.languages.default
        defaults = self._cfg.pipeline.sources.defaults
        now = self._clock.now()
        async with self._db.tx() as repos:
            existing = await repos.sources.by_url_key(key)
            if existing is not None:
                if existing.active:
                    return Reply(
                        f"ℹ️ این منبع از قبل هست: <code>{existing.id}</code> "
                        f"{esc(existing.name)} — /source {existing.id}"
                    )
                existing.active = True
                existing.scene = request.scene or existing.scene
                existing.updated_by = admin_id
                existing.updated_at = now
                source, action = existing, "دوباره فعال شد"
            else:
                added = await repos.sources.add(
                    {
                        "name": name,
                        "kind": request.kind.value,
                        "url": url,
                        "url_key": key,
                        "site_url": None,
                        "language": None,
                        "scene": scene,
                        "reliability": defaults.reliability.value,
                        "priority": defaults.priority,
                        "scope": defaults.scope.value,
                        "mode": defaults.mode.value if defaults.mode else None,
                        "require_review": defaults.require_review,
                        "active": True,
                        "terms_ok": False,
                        "link_pattern": None,
                        "fetch_interval_minutes": defaults.fetch_interval_minutes,
                        "consecutive_failures": 0,
                        "added_by": admin_id,
                        "updated_by": admin_id,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                if added is None:
                    return Reply("ℹ️ این منبع همین الان ثبت شد. /sources")
                source, action = added, "اضافه شد"
            warning = await self._no_channel(repos, source.scene)
            await repos.logs.add(
                "public_source_added", now, source_id=source.id, by=admin_id, scene=source.scene
            )
            sid, kind, scene_label = source.id, source.kind, self._describe(source.scene)
            terms_ok, first, shown = source.terms_ok, source.last_success_at is None, source.name
        lines = [
            f"✅ منبع <code>{sid}</code> ({esc(shown)}) {action}.",
            f"نوع: {KIND_FA.get(kind, kind)} · زبان و کانال مقصد: {esc(scene_label)}",
        ]
        if warning:
            lines.append(warning)
        if kind == SourceKind.WEB.value and not terms_ok:
            lines.append(
                "⏸ منبع وب فقط وقتی خوانده می‌شود که شرایط استفادهٔ سایت را بررسی کنید و اجازهٔ "
                f"خواندنش را تأیید کنید: <code>/source {sid} terms on</code> "
                "(robots.txt هم همیشه رعایت می‌شود)."
            )
        if first:
            lines.append(
                "اولین خواندن فقط خبرهای فعلیِ منبع را «دیده‌شده» علامت می‌زند و چیزی منتشر "
                "نمی‌کند؛ از آن به بعد خبرهای تازه منتشر می‌شوند."
            )
        lines.append(f"تنظیمات: /source {sid} · خواندن فوری: /fetch {sid}")
        return Reply("\n".join(lines))

    # ---------------------------------------------------------------- /source
    async def _get(self, repos: Repos, raw: str) -> Source | str:
        value = raw.strip()
        if not value.isdigit() or len(value) > 18:
            return "شمارهٔ منبع را بنویسید، مثل <code>/source 3</code> (فهرست: /sources)"
        source = await repos.sources.get(int(value))
        return source if source is not None else f"منبعی با شمارهٔ {esc(value)} نیست. /sources"

    def _source_text(self, source: Source) -> str:
        now = self._clock.now()
        mode = texts.MODE_FA[source.mode] if source.mode else "پیش‌فرض مقصد"
        lines = [
            f"<b>🌐 منبع <code>{source.id}</code>: {esc(source.name)}</b>"
            + ("" if source.active else " (⛔️ غیرفعال)"),
            f"لینک: {esc(source.url)}",
            f"نوع: {KIND_FA.get(source.kind, source.kind)}",
            f"scene (زبان و کانال مقصد): {esc(self._describe(source.scene))}",
            f"language (زبان متن منبع): {esc(source.language or 'خودکار')}",
            f"reliability (اعتبار): {esc(Reliability(source.reliability).label_fa)}",
            f"priority (اولویت): {_digits(source.priority)}",
            f"scope: {esc(SCOPE_FA.get(source.scope, source.scope))}",
            f"mode (حالت): {esc(mode)}",
            f"review (بازبینی دستی): {texts.on_off(source.require_review)}",
            f"interval (فاصلهٔ خواندن): {_digits(source.fetch_interval_minutes)} دقیقه",
        ]
        if source.kind == SourceKind.WEB.value:
            lines.append(f"terms (شرایط سایت تأیید شده): {texts.on_off(source.terms_ok)}")
            lines.append(f"pattern (الگوی لینک خبرها): {esc(source.link_pattern or '-')}")
        lines.append(f"active: {texts.on_off(source.active)}")
        lines.append(
            f"آخرین خواندن: {_ago(now, source.last_fetched_at)} · موفق: "
            f"{_ago(now, source.last_success_at)}"
        )
        if source.consecutive_failures:
            lines.append(
                f"⚠️ خطای پیاپی: {_digits(source.consecutive_failures)} — "
                f"{esc(truncate(source.last_error or '-', 200))}"
            )
        if source.robots_allowed is False:
            lines.append(f"⛔️ robots.txt: {esc(source.robots_reason or 'اجازه نمی‌دهد')}")
        lines.append("")
        lines.append(
            f"تغییر: <code>/source {source.id} کلید مقدار</code> — کلیدها: "
            + ", ".join(SOURCE_KEYS)
        )
        return "\n".join(lines)

    async def source(self, raw: str, key: str | None, value: str | None, admin_id: int) -> Reply:
        async with self._db.tx() as repos:
            source = await self._get(repos, raw)
            if isinstance(source, str):
                return Reply(source)
            if key is None:
                return Reply(self._source_text(source))
            if value is None:
                return Reply(
                    f"مقدار را هم بنویسید: <code>/source {source.id} {esc(key)} مقدار</code>"
                )
            if key not in SOURCE_KEYS:
                return Reply(f"❌ کلیدهای مجاز: {', '.join(SOURCE_KEYS)}")
            try:
                parsed = self._parse(source, key, value)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            now = self._clock.now()
            setattr(source, SOURCE_KEYS[key], parsed)
            if key in ("interval", "active", "terms", "scene"):
                source.next_fetch_at = None  # read again soon with the new setting
            source.updated_by = admin_id
            source.updated_at = now
            await repos.logs.add(
                "public_source_setting",
                now,
                source_id=source.id,
                key=key,
                value=value[:100],
                by=admin_id,
            )
            text = self._source_text(source)
            if key == "scene":
                warning = await self._no_channel(repos, source.scene)
                if warning:
                    text = f"{warning}\n\n{text}"
        return Reply(text)

    def _parse(self, source: Source, key: str, raw: str) -> Any:
        cfg = self._cfg.pipeline.sources
        match key:
            case "name":
                name = clean_text(raw).replace("\n", " ").strip()
                if not 1 <= len(name) <= MAX_NAME:
                    raise SettingError(f"نام ۱ تا {MAX_NAME} نویسه")
                return name
            case "reliability":
                return enum_value(Reliability)(raw).value
            case "priority":
                return int_value(0, 100)(raw)
            case "scope":
                return enum_value(SourceScope)(raw).value
            case "mode":
                mode = enum_value(Mode, nullable=True)(raw)
                return mode.value if mode else None
            case "interval":
                return int_value(cfg.min_interval_minutes, 1440)(raw)
            case "language":
                value = raw.strip().lower()
                if value in _CLEARS:
                    return None
                if not _WRITING_LANGUAGE.match(value):
                    raise SettingError("کد دوحرفی زبان متن منبع (مثل en، ru، fa) یا auto")
                return value
            case "scene":
                return parse_language(raw, self._cfg.languages.codes)
            case "terms" | "pattern" if source.kind != SourceKind.WEB.value:
                raise SettingError("این کلید فقط برای منبع وب است")
            case "pattern":
                value = raw.strip()
                if value.lower() in _CLEARS:
                    return None
                if len(value) > MAX_PATTERN:
                    raise SettingError(f"الگو حداکثر {MAX_PATTERN} نویسه")
                problem = link_pattern_problem(value)
                if problem is not None:
                    raise SettingError(f"{PATTERN_FA[problem]} {PATTERN_HELP}")
                return value
            case _:  # review, terms, active
                return parse_bool(raw)

    async def remove(self, raw: str, admin_id: int) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            source = await self._get(repos, raw)
            if isinstance(source, str):
                return Reply(source)
            if not source.active:
                return Reply(f"ℹ️ منبع <code>{source.id}</code> از قبل غیرفعال است.")
            source.active = False
            source.updated_by = admin_id
            source.updated_at = now
            await repos.logs.add("public_source_removed", now, source_id=source.id, by=admin_id)
            return Reply(
                f"🗑 منبع <code>{source.id}</code> {esc(source.name)} غیرفعال شد؛ دیگر خوانده "
                f"نمی‌شود و خبرهای صفش منتشر نمی‌شوند. (سابقه‌اش می‌ماند؛ دوباره: "
                f"<code>/source {source.id} active on</code>)"
            )

    async def fetch_now(self, raw: str, admin_id: int) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            source = await self._get(repos, raw)
            if isinstance(source, str):
                return Reply(source)
            if not source.active:
                return Reply(f"منبع <code>{source.id}</code> غیرفعال است.")
            if source.kind == SourceKind.WEB.value and not source.terms_ok:
                return Reply(
                    "منبع وب تا تأیید شرایط سایت خوانده نمی‌شود: "
                    f"<code>/source {source.id} terms on</code>"
                )
            warning = await self._no_channel(repos, source.scene)
            if warning:
                return Reply(warning)
            source.next_fetch_at = now
            await repos.logs.add("public_source_fetch", now, source_id=source.id, by=admin_id)
            enabled = bool(await repos.settings.get(SOURCES_ENABLED_KEY, True))
        seconds = _digits(int(self._cfg.pipeline.sources.tick_seconds))
        text = (
            f"🔄 منبع <code>{source.id}</code> در نوبت خواندن است (تا حدود {seconds} ثانیهٔ "
            f"دیگر). نتیجه: /source {source.id}"
        )
        if not enabled:
            text += "\n⏸ خواندن منابع خاموش است: /settings sources on"
        return Reply(text)

    # ---------------------------------------------------------------- /publish <url>
    async def publish_url(self, args: str, admin_id: int) -> Reply:
        """``/publish <url> [language]``: one article the admin chose. The collector reads its
        page (robots.txt applies), the AI writes the summary in the channel's language, and it
        is published unless a safety reason sends it to review (an admin's item skips only the
        channel's score gates and auto-publish switch). An item the bot left out (old, or not
        about the channel's rap) is processed again the same way."""
        words = args.split()
        if not words or len(words) > 2:
            return Reply(
                "لینک خبر را بنویسید: <code>/publish https://site.example/news/1 [زبان]</code>"
            )
        checked = self._check_url(words[0])
        if isinstance(checked, str):
            return Reply(f"❌ {checked}")
        url, key = checked
        chosen: str | None = None
        if len(words) == 2:
            try:
                chosen = parse_language(words[1], self._cfg.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
        now = self._clock.now()
        attempts = self._cfg.pipeline.publish.max_attempts
        async with self._db.tx() as repos:
            existing = await repos.articles.by_url_key(key)
            scene = chosen or (existing.scene if existing else self._cfg.languages.default)
            warning = await self._no_channel(repos, scene, "این خبر منتشر نمی‌شود")
            if warning:
                return Reply(warning)
            if existing is not None:
                again = self._again(existing)
                if again is None:
                    return Reply(self._known(existing))
                # processed again from the start, as the admin's own item
                existing.status = ArticleStatus.RECEIVED.value
                existing.status_reason = None
                existing.scene = scene
                existing.meta = {**(existing.meta or {}), **again, "manual": admin_id}
                existing.review = None
                existing.duplicate_of = None
                existing.duplicate_info = None
                existing.processed_at = None
                existing.added_by = admin_id
                existing.updated_at = now
                article = existing
            else:
                inserted = await repos.articles.insert(
                    {
                        "origin": ArticleOrigin.MANUAL.value,
                        "guid": url[:512],
                        "url": url,
                        "url_key": key,
                        "title": url[:300],  # the page's own headline replaces it
                        "description": "",
                        "content": "",
                        "tags": [],
                        "scene": scene,
                        "status": ArticleStatus.RECEIVED.value,
                        "meta": {"fetch": "pending", "manual": admin_id},
                        "added_by": admin_id,
                        "fetched_at": now,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                if inserted is None:
                    return Reply("ℹ️ این لینک همین الان ثبت شد.")
                article = inserted
            await enqueue_article(repos, article.id, now, attempts, again=True)
            await repos.logs.add("manual_publish", now, article_id=article.id, by=admin_id)
            sid = short_id(article.id)
        return Reply(
            f"🔗 در صف خواندن و خلاصه‌سازی: <code>{sid}</code> — برای کانال "
            f"{esc(self._describe(scene))}.\nصفحه با رعایت robots.txt خوانده می‌شود؛ اگر خبر "
            "حساس باشد یا بررسی خودکار ایرادی بگیرد، اول برای تأیید می‌آید. گزارش: "
            f"/post {sid}"
        )

    @staticmethod
    def _again(article: Article) -> dict[str, Any] | None:
        """What to change to process a known link again (None: it cannot be, its status says
        why): a /publish whose page could not be read is read again; an item the bot left out
        (old, unrelated) or an admin rejected is processed again as the admin's own. A
        published, uncertain or in-flight item never is (D-13: never posted twice)."""
        if (
            article.origin == ArticleOrigin.MANUAL.value
            and (article.meta or {}).get("fetch") == "failed"
        ):
            return {"fetch": "pending"}
        if article.status in (
            ArticleStatus.IGNORED_OLD.value,
            ArticleStatus.IGNORED_IRRELEVANT.value,
            ArticleStatus.REJECTED.value,
        ):
            return {}
        return None

    @staticmethod
    def _known(article: Article) -> str:
        sid = short_id(article.id)
        status = texts.STATUS_FA.get(article.status, article.status)
        text = f"ℹ️ این لینک قبلاً ثبت شده: <code>{sid}</code> (وضعیت: {esc(status)})."
        if article.status in (
            ArticleStatus.IGNORED_DUPLICATE.value,
            ArticleStatus.PENDING_REVIEW.value,
        ):
            text += f" برای انتشار: /approve {sid}"
        elif article.status == ArticleStatus.FAILED.value:
            text += f" تلاش دوباره: /retry {sid}"
        return text + f" · گزارش: /post {sid}"

    # ---------------------------------------------------------------- terminology
    def _term_language(self, raw: str) -> tuple[str, str]:
        """D-62: ``ru Diss = дисс`` → ("ru", "Diss = дисс"): a first word that is a configured
        language code chooses that language's dictionary; otherwise the Persian one, as before
        (a Persian term that starts with a code is written after ``fa``)."""
        word, _, rest = raw.strip().partition(" ")
        code = word.lower()
        if code in self._cfg.languages.codes:
            return code, rest.strip()
        return TERMS_LANGUAGE, raw

    def _term_suffix(self, language: str) -> str:
        if language == TERMS_LANGUAGE:
            return ""
        return f" — فرهنگ {esc(self._cfg.languages.pack(language).name_fa)}"

    async def terms_text(self, raw: str = "") -> Reply:
        words = raw.split()
        if words and words[0].lower() not in self._cfg.languages.codes:
            codes = ", ".join(self._cfg.languages.codes)
            return Reply(f"❌ زبان‌های مجاز: {esc(codes)} · مثل <code>/terms ru</code>")
        language = words[0].lower() if words else TERMS_LANGUAGE
        entries = await self._terms.entries(language)
        if language != TERMS_LANGUAGE:
            return Reply(self._other_terms_text(language, entries))
        if not entries:
            return Reply(
                "فرهنگ اصطلاحات خالی است. افزودن: <code>/addterm Diss Track = دیس‌ترک</code>"
            )
        lines = [f"<b>📚 فرهنگ اصطلاحات</b> ({_digits(len(entries))})"]
        for entry in entries:
            mark = "✍️" if entry.origin == "admin" else "•"
            note = f" — {esc(entry.note)}" if entry.note else ""
            lines.append(f"{mark} {esc(entry.term)} ← {esc(entry.fa)}{note}")
        lines.append(
            "\nافزودن یا تغییر: <code>/addterm Term = معادل | توضیح</code> · خاموش: "
            "<code>/removeterm Term</code>\n(فقط در متن‌های فارسی به کار می‌رود)"
        )
        others = [code for code in self._cfg.languages.codes if code != TERMS_LANGUAGE]
        if others:
            lines.append("فرهنگ زبان‌های دیگر: " + " · ".join(f"/terms {code}" for code in others))
        return Reply("\n".join(lines))

    def _other_terms_text(self, language: str, entries: list[Entry]) -> str:
        name = esc(self._cfg.languages.describe(language))
        label = esc(self._cfg.languages.pack(language).name_fa)
        usage = (
            f"افزودن یا تغییر: <code>/addterm {language} Term = معادل | توضیح</code> · خاموش: "
            f"<code>/removeterm {language} Term</code>"
        )
        if not entries:
            return f"فرهنگ اصطلاحات {name} خالی است.\n{usage}"
        lines = [f"<b>📚 فرهنگ اصطلاحات {name}</b> ({_digits(len(entries))})"]
        for entry in entries:
            mark = "✍️" if entry.origin == "admin" else "•"
            note = f" — {esc(entry.note)}" if entry.note else ""
            lines.append(f"{mark} {esc(entry.term)} ← {esc(entry.fa)}{note}")
        lines.append(f"\n{usage}\n(فقط در متن‌هایی که به {label} نوشته می‌شوند)")
        return "\n".join(lines)

    async def add_term(self, raw: str, admin_id: int) -> Reply:
        language, rest = self._term_language(raw)
        label = self._cfg.languages.pack(language).name_fa
        try:
            entry = await self._terms.add(rest, admin_id, language, label)
        except TermError as exc:
            return Reply(f"❌ {esc(str(exc))}")
        suffix = self._term_suffix(language)
        return Reply(f"✅ اصطلاح ذخیره شد: {esc(entry.term)} ← {esc(entry.fa)}{suffix}")

    async def remove_term(self, raw: str, admin_id: int) -> Reply:
        language, rest = self._term_language(raw)
        listing = "/terms" if language == TERMS_LANGUAGE else f"/terms {language}"
        if not rest.strip():
            example = "" if language == TERMS_LANGUAGE else f"{language} "
            return Reply(f"اصطلاح را بنویسید: <code>/removeterm {example}Diss Track</code>")
        if not await self._terms.remove(rest, admin_id, language):
            return Reply(f"اصطلاح «{esc(rest.strip())}» در فرهنگ نیست. {listing}")
        suffix = self._term_suffix(language)
        return Reply(f"🗑 اصطلاح «{esc(rest.strip())}» دیگر به کار نمی‌رود.{suffix}")

    # ---------------------------------------------------------------- /settings
    async def settings(self, what: str | None, value: str | None, admin_id: int) -> Reply:
        keys = {
            "ai": AI_ENABLED_KEY,
            "sources": SOURCES_ENABLED_KEY,
            "breaking": BREAKING_ENABLED_KEY,  # Phase 4 (D-38)
            "daily": DAILY_ENABLED_KEY,  # Phase 5 (D-44)
            "weekly": WEEKLY_ENABLED_KEY,  # Phase 5 (D-45)
        }
        if what is not None:
            if what not in keys:
                return Reply(
                    "❌ کلیدهای مجاز: ai، sources، breaking، daily، weekly — مثل "
                    "<code>/settings ai off</code>"
                )
            if value is None:
                return Reply(f"on یا off؟ <code>/settings {what} off</code>")
            try:
                on = parse_bool(value)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            now = self._clock.now()
            async with self._db.tx() as repos:
                await repos.settings.set(keys[what], on, now)
                await repos.logs.add("setting", now, key=keys[what], value=on, by=admin_id)
        return Reply(await self.settings_text())

    async def settings_text(self) -> str:
        cfg = self._cfg.pipeline.ai
        daily = self._cfg.pipeline.daily
        async with self._db.tx() as repos:
            ai_on = bool(await repos.settings.get(AI_ENABLED_KEY, True))
            sources_on = bool(await repos.settings.get(SOURCES_ENABLED_KEY, True))
            breaking_on = bool(await repos.settings.get(BREAKING_ENABLED_KEY, True))
            daily_on = bool(await repos.settings.get(DAILY_ENABLED_KEY, True))
            weekly_on = bool(await repos.settings.get(WEEKLY_ENABLED_KEY, True))
            count = len(await repos.sources.all(active_only=True))
        used = await self._ai.calls_today()
        provider = self._ai.provider.name
        lines = [
            "<b>⚙️ تنظیمات</b>",
            f"ai (هوش مصنوعی): {texts.on_off(ai_on)} — ارائه‌دهنده: "
            + ("ندارد" if provider == "none" else esc(provider)),
            f"   مصرف امروز: {_digits(used)} از {_digits(cfg.max_calls_per_day)} درخواست",
            f"sources (خواندن سایت‌ها و RSS): {texts.on_off(sources_on)} — "
            f"{_digits(count)} منبع فعال",
            f"breaking (🚨 خبر فوری): {texts.on_off(breaking_on)}"
            + ("" if self._cfg.pipeline.breaking.enabled else " — در pipeline.yaml خاموش است"),
            f"daily (🎤 گزارش روزانهٔ کانال‌ها، ساعت {_digits_text(daily.time)}): "
            f"{texts.on_off(daily_on)}"
            + ("" if daily.enabled else " — در pipeline.yaml خاموش است"),
            f"weekly (🗓 گزارش هفتگی ادمین‌ها): {texts.on_off(weekly_on)}"
            + ("" if self._cfg.pipeline.weekly.enabled else " — در pipeline.yaml خاموش است"),
            "",
            "تغییر: <code>/settings ai off</code> · <code>/settings sources on</code>",
        ]
        if provider == "none":
            lines.insert(
                3,
                "   (بدون هوش مصنوعی خبرهای زبان‌های دیگر برای تأیید می‌آیند و حالت‌های "
                "بازنویسی و خلاصه اجرا نمی‌شوند)",
            )
        return "\n".join(lines)
