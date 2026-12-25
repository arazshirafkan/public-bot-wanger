"""Artists and events for the admins (Phase 3, spec §8, §11; docs/DECISIONS.md D-29 … D-35):
``/artists``, ``/artist``, ``/events`` and ``/event``.

The registry is the admins': a name the AI found is only a candidate («پیشنهادی») until an
admin verifies it, and real names, countries and cities are written by admins only (golden
rule 9). An event's members, claims, versions and statuses are shown as they are; an admin can
merge two events that are one piece of news (a duplicate the machine missed), and split out an
item that joined an event by mistake (D-52). Every input is validated (spec §8); replies are in
Persian.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import Reply
from wanger_rapnews.channel_settings import SettingError, parse_language
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc, safe_href
from wanger_rapnews.core.text import clean_text, to_persian_digits, truncate
from wanger_rapnews.enums import (
    ArtistCategory,
    EventState,
    LinkedBy,
    MemberRole,
    PostStatus,
    Verification,
)
from wanger_rapnews.intelligence.events import EventService, MergeSettled, merge_names
from wanger_rapnews.intelligence.items import ItemRef
from wanger_rapnews.intelligence.mentions import (
    MATCH_DEFAULT,
    MATCH_OFF,
    MATCH_ON,
    REGISTRY_MATCH_KEY,
    cased,
    match_modes,
)
from wanger_rapnews.intelligence.status import StatusService
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.article_review import resolve
from wanger_rapnews.processing.similarity import merge_centroids, name_key
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Album, Artist, Event, TelegramPost, Track
from wanger_rapnews.storage.repositories import Repos, short_id

MAX_NAME = 100
MAX_FIELD = 64
MAX_ID = 10**12
#: lines of one /event reply (Telegram's 4096-character limit is enforced by the notifier too)
MAX_MEMBERS_SHOWN = 15
MAX_CLAIMS_SHOWN = 12
MAX_EVENTS_OF_ARTIST = 8

#: D-63: /artists match <id> on|off|default
MATCH_WORDS = {
    "on": MATCH_ON,
    "روشن": MATCH_ON,
    "off": MATCH_OFF,
    "خاموش": MATCH_OFF,
    "default": MATCH_DEFAULT,
    "پیش‌فرض": MATCH_DEFAULT,
}
MATCH_USAGE = (
    "مثل <code>/artists match 12</code> (وضعیت)، <code>/artists match 12 on</code> (همهٔ نوشتارها)، "
    "<code>off</code> (هیچ) یا <code>default</code> (فقط لاتین و سیریلیکِ با حرف بزرگ)"
)


def _match_text(artist: Artist, mode: str) -> str:
    """D-63: what the registry finds of ``artist`` when the AI could not read a news item."""
    name = esc(artist.stage_name)
    spellings = list(dict.fromkeys([artist.stage_name, *(artist.aliases or [])]))
    every = "، ".join(f"«{esc(s)}»" for s in spellings)
    latin = [s for s in spellings if cased(s)]
    other = [s for s in spellings if not cased(s)]
    head = f"🔎 <b>{name}</b> — خبری که AI نخوانده (ترند و خط زمانی):"
    if mode == MATCH_OFF:
        return f"{head}\nهیچ نوشتاری پیدا نمی‌شود (<code>/artists match {artist.id} default</code>)."
    if mode == MATCH_ON:
        return (
            f"{head}\nهمهٔ نوشتارها پیدا می‌شوند: {every}\n⚠️ نوشتاری که واژهٔ روزمره هم هست "
            "(مثل «هیچ‌کس» به معنی هیچ کسی) خبرهای بی‌ربط را هم به این هنرمند وصل می‌کند."
        )
    lines = [head]
    if latin:
        found = "، ".join(f"«{esc(s)}»" for s in latin)
        lines.append(f"فقط وقتی با حرف بزرگ در متن آمده باشد: {found}")
    else:
        lines.append("نوشتار لاتین یا سیریلیک ندارد؛ چیزی پیدا نمی‌شود.")
    if other:
        found = "، ".join(f"«{esc(s)}»" for s in other)
        lines.append(
            f"نوشتار فارسی ({found}) فقط با <code>/artists match {artist.id} on</code>: "
            "فارسی حرف بزرگ ندارد و خیلی از نام‌ها واژهٔ روزمره هم هستند."
        )
    return "\n".join(lines)


ARTISTS_USAGE = (
    "<b>🎤 هنرمندها</b>\n"
    "/artists — هنرمندهای تأییدشده\n"
    "/artists candidates — نام‌هایی که AI در خبرها دیده (تأییدنشده)\n"
    "/artists search &lt;نام&gt; — جست‌وجو\n"
    "/artists add &lt;نام&gt; [زبان] — افزودن هنرمند تأییدشده\n"
    "/artists alias &lt;id&gt; &lt;نوشتار دیگر&gt; — نوشتار دیگری از نام\n"
    "/artists unalias &lt;id&gt; &lt;نوشتار&gt; — حذف یک نوشتار\n"
    "/artists verify &lt;id&gt; — تأیید یک نام پیشنهادی\n"
    "/artists priority &lt;id&gt; &lt;۰ تا ۱۰۰&gt; — اولویت خبری (فقط ترتیب خبرها، نه ارزش هنری)\n"
    "/artists remove &lt;id&gt; — کنار گذاشتن\n"
    "/artists merge &lt;id&gt; &lt;id مقصد&gt; — یکی‌کردن دو هنرمند\n"
    "/artists match &lt;id&gt; [on|off|default] — نوشتارهایی که بدون AI در متن پیدا می‌شوند "
    "(ترند و خط زمانی)\n"
    "/artist &lt;id یا نام&gt; [کلید مقدار] — جزئیات؛ کلیدها: category، realname، country، "
    "city، link، name، priority"
)
ARTIST_KEYS = ("category", "realname", "country", "city", "link", "name", "priority")
EVENTS_USAGE = (
    "/events [زبان] — رویدادهای اخیر (هر رویداد = یک خبر از چند منبع)\n"
    "/event &lt;id&gt; — منابع، ادعاها و وضعیت یک رویداد\n"
    "/event &lt;id&gt; merge &lt;id دیگر&gt; — یکی‌کردن دو رویدادِ یک خبر\n"
    "/event &lt;id&gt; split &lt;شناسهٔ پست یا خبر&gt; — جدا کردن خبری که اشتباهی به رویداد پیوسته"
)
SPLIT_USAGE = "مثل <code>/event 12 split 1a2b3c4d</code> (آن پست یا خبر از رویداد ۱۲ جدا می‌شود)"
#: D-52: why ``/event <id> split <item>`` changed nothing ({n}: the event in Persian digits)
SPLIT_REFUSED = {
    "missing": "رویداد {n} یا این {label} پیدا نشد.",
    "merged": (
        "رویداد {n} در رویداد دیگری ادغام شده؛ منبع‌هایش آنجاست (<code>/event {event}</code>)."
    ),
    "not_member": "این {label} عضو رویداد {n} نیست (منبع‌ها: <code>/event {event}</code>).",
    "lead": (
        "{label} اصلیِ رویداد جدا نمی‌شود. منبع‌های دیگر را جدا کنید؛ اگر چندتایشان یک خبرند، "
        "بعد با <code>/event … merge …</code> یکی‌شان کنید."
    ),
    "copy": (
        "این {label} کپی متنیِ همان خبر است (تکراری دقیق یا نزدیک) و جدا نمی‌شود. "
        "اگر خبر دیگری است و باید منتشر شود: <code>/approve {sid}</code>"
    ),
}


def fa(number: int) -> str:
    return to_persian_digits(str(number))


def _id(raw: str) -> int | None:
    value = raw.strip().lstrip("#")
    if not value.isdigit() or not (0 < int(value) < MAX_ID):
        return None
    return int(value)


def _name(raw: str) -> str:
    """A cleaned name, or raises SettingError with a Persian message."""
    value = clean_text(raw).replace("\n", " ")
    if not value or len(value) > MAX_NAME:
        raise SettingError(f"نام باید ۱ تا {fa(MAX_NAME)} نویسه باشد.")
    if len(name_key(value)) < 2:
        raise SettingError("نام باید دست‌کم دو حرف داشته باشد.")
    return value


def _field(raw: str) -> str | None:
    value = clean_text(raw).replace("\n", " ")
    if value in ("-", "حذف"):
        return None
    if not value or len(value) > MAX_FIELD:
        raise SettingError(f"مقدار باید ۱ تا {fa(MAX_FIELD)} نویسه باشد («-» برای پاک‌کردن).")
    return value


def _category(raw: str) -> str:
    value = raw.strip().lower()
    by_fa = {label: code for code, label in texts.ARTIST_CATEGORY_FA.items()}
    value = by_fa.get(value, value)
    try:
        return ArtistCategory(value).value
    except ValueError:
        choices = "، ".join(
            f"{c.value} ({texts.ARTIST_CATEGORY_FA[c.value]})" for c in ArtistCategory
        )
        raise SettingError(f"دستهٔ معتبر: {choices}") from None


def _priority(raw: str) -> int:
    value = raw.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    if not value.isdigit() or not 0 <= int(value) <= 100:
        raise SettingError("اولویت عددی از ۰ تا ۱۰۰ است.")
    return int(value)


def _done(value: str | None) -> str:
    return "پاک شد" if value is None else "ثبت شد"


#: D-55: items named one by one in a merge's reply (a merged event rarely has more waiting)
MERGE_LISTED = 10


def merge_reply(keep_id: int, other_id: int, moved: int, settled: MergeSettled | None) -> str:
    """The admin's answer to ``/event <keep> merge <other>`` (D-55: what changed, by item)."""
    lines = [
        f"✅ رویداد {fa(other_id)} در {fa(keep_id)} ادغام شد ({fa(moved)} منبع). "
        "وضعیت دوباره حساب شد."
    ]
    if settled is None:  # no event service in this run: the waiting items are the admin's
        lines.append("پست‌های منتشرنشدهٔ آن تغییری نکردند؛ اگر لازم است /reject کنید.")
    else:
        lead = settled.lead
        if settled.lead_changed is not None and lead is not None:
            why = (
                f"چون آن منتشر شده بود و خبر اصلیِ رویداد {fa(keep_id)} نه"
                if settled.lead_changed == "out"
                else f"چون خبر اصلیِ رویداد {fa(keep_id)} دیگر منتشر نمی‌شود"
            )
            lines.append(
                f"خبر اصلیِ رویداد حالا {lead.label_fa} <code>{lead.short}</code> است، {why}."
            )
        for ref in settled.duplicates[:MERGE_LISTED]:
            lines.append(
                f"• {ref.label_fa} <code>{ref.short}</code> منتظر بود و حالا «تکراری» است؛ "
                f"منتشر نمی‌شود. برای انتشارش با وجود این: <code>/approve {ref.short}</code>"
            )
        for ref in settled.decided[:MERGE_LISTED]:
            lines.append(
                f"• {ref.label_fa} <code>{ref.short}</code> پیش‌تر تأیید یا منتشر شده بود و "
                "دست نخورد؛ اگر دو بار منتشر شد: "
                f"<code>/correct {ref.short} delete</code>"
            )
        rest = max(0, len(settled.duplicates) - MERGE_LISTED)
        rest += max(0, len(settled.decided) - MERGE_LISTED)
        if rest:
            lines.append(f"و {fa(rest)} مورد دیگر (فهرست کامل: <code>/event {keep_id}</code>)")
    lines.append(f"جزئیات: <code>/event {keep_id}</code>")
    return "\n".join(lines)


def status_fa(value: str | None) -> str:
    if not value:
        return "بدون ادعا"
    verification = Verification(value)
    return f"{verification.icon} {verification.label_fa}"


def _when(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%d %H:%M UTC") if moment else "-"


#: the importance signals' Persian names (Phase 4, D-37)
SIGNAL_FA = {
    "category": "دسته",
    "artist": "هنرمند",
    "sources": "منبع‌ها",
    "verification": "وضعیت",
    "source_priority": "اولویت منبع",
    "ai": "AI",
}


def importance_lines(event: Event) -> list[str]:
    """Phase 4: the importance of an event with its signals, and its «🚨» moment."""
    out: list[str] = []
    if event.importance is not None:
        parts = (event.importance_details or {}).get("parts") or {}
        shown = "، ".join(
            f"{SIGNAL_FA.get(name, name)} {fa(int(value))}" for name, value in parts.items()
        )
        out.append(f"اهمیت: {fa(event.importance)} از ۱۰۰" + (f" ({shown})" if shown else ""))
    if event.breaking_at is not None:
        out.append(f"🚨 خبر فوری از {_when(event.breaking_at)}")
    return out


class IntelAdmin:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        status: StatusService | None = None,
        events: EventService | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._status = status
        #: D-52: ``/event <id> split <item>``
        self._events = events

    # ---------------------------------------------------------------- /artists
    async def artists(self, args: str, admin_id: int) -> Reply:
        parts = args.split(maxsplit=1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            match sub:
                case "":
                    return await self._listing(verified=True)
                case "candidates" | "پیشنهادی":
                    return await self._listing(verified=False)
                case "search":
                    return await self._search(rest)
                case "add":
                    return await self._add(rest, admin_id)
                case "alias" | "unalias":
                    return await self._alias(rest, admin_id, remove=sub == "unalias")
                case "verify":
                    return await self._set(rest, admin_id, "verified", "on")
                case "priority":
                    words = rest.split()
                    if len(words) != 2:
                        return Reply("مثل <code>/artists priority 12 70</code>")
                    return await self._set(words[0], admin_id, "priority", words[1])
                case "remove":
                    return await self._set(rest, admin_id, "active", "off")
                case "merge":
                    return await self._merge(rest, admin_id)
                case "match":
                    return await self._match(rest, admin_id)
                case _:
                    return Reply(ARTISTS_USAGE)
        except SettingError as exc:
            return Reply(f"❌ {esc(str(exc))}")

    async def _listing(self, *, verified: bool) -> Reply:
        limit = self._cfg.pipeline.intelligence.artists_list_limit
        async with self._db.tx() as repos:
            rows = await repos.artists.listing(None, verified=verified, limit=limit)
            counts = await repos.artists.counts()
        total_verified = sum(n for (_, v), n in counts.items() if v)
        total_candidates = sum(n for (_, v), n in counts.items() if not v)
        title = "هنرمندهای تأییدشده" if verified else "نام‌های پیشنهادی (تأییدنشده)"
        lines = [
            f"<b>🎤 {title}</b>",
            f"تأییدشده: {fa(total_verified)} · پیشنهادی: {fa(total_candidates)}",
        ]
        if not rows:
            lines.append(
                "هنوز هنرمندی ثبت نشده. افزودن: <code>/artists add نام</code>"
                if verified
                else "نام پیشنهادی‌ای نیست."
            )
        lines += [self._line(a) for a in rows]
        if not verified and rows:
            lines.append("\nتأیید: <code>/artists verify &lt;id&gt;</code>")
        return Reply("\n".join(lines))

    @staticmethod
    def _line(artist: Artist) -> str:
        category = texts.ARTIST_CATEGORY_FA.get(artist.category, artist.category)
        flag = "" if artist.verified else " · پیشنهادی"
        return (
            f"• <code>{artist.id}</code> {esc(artist.stage_name)} — {esc(category)} · "
            f"{esc(artist.scene)} · اولویت {fa(artist.news_priority_score)} · "
            f"{fa(artist.mentions)} خبر{flag}"
        )

    async def _search(self, raw: str) -> Reply:
        key = name_key(raw)
        if len(key) < 2:
            return Reply("مثل <code>/artists search هیچکس</code>")
        async with self._db.tx() as repos:
            limit = self._cfg.pipeline.intelligence.artists_list_limit
            found = await repos.artists.search(key, limit)
        if not found:
            return Reply(f"هنرمندی با «{esc(raw.strip()[:MAX_NAME])}» پیدا نشد.")
        return Reply("\n".join(["<b>🔎 نتیجه</b>", *(self._line(a) for a in found)]))

    async def _add(self, raw: str, admin_id: int) -> Reply:
        words = raw.split()
        if not words:
            return Reply(
                "مثل <code>/artists add هیچ‌کس</code> یا <code>/artists add Моргенштерн ru</code>"
            )
        scene = self._cfg.languages.code(None)
        if len(words) > 1 and words[-1].lower() in self._cfg.languages.codes:
            scene = parse_language(words[-1], self._cfg.languages.codes)
            raw = raw.rsplit(maxsplit=1)[0]
        name = _name(raw)
        key = name_key(name)
        now = self._clock.now()
        async with self._db.tx() as repos:
            owner = await repos.artists.alias_owner(scene, key)
            if owner is not None:
                existing = await repos.artists.get(owner)
                assert existing is not None
                hint = "" if existing.verified else f" (پیشنهادی؛ تأیید: /artists verify {owner})"
                return Reply(
                    f"این نام از قبل هست: <code>{owner}</code> {esc(existing.stage_name)}{hint}"
                )
            artist = await repos.artists.add(
                Artist(
                    scene=scene, stage_name=name, name_key=key, aliases=[],
                    category=ArtistCategory.RAPPER.value, active=True, official_links=[],
                    social_links=[], news_priority_score=50, verified=True, mentions=0,
                    added_by=admin_id, updated_by=admin_id, created_at=now, updated_at=now,
                )
            )  # fmt: skip
            await repos.artists.add_alias(artist, name, key, now)
            await repos.logs.add("artist_added", now, artist_id=artist.id, by=admin_id)
        return Reply(
            f"✅ هنرمند <code>{artist.id}</code> {esc(name)} ({esc(scene)}) ثبت شد.\n"
            f"دسته: رپر — تغییر: <code>/artist {artist.id} category producer</code>"
        )

    async def _get(self, repos: Repos, raw: str) -> Artist | str:
        artist_id = _id(raw)
        if artist_id is None:
            return "شناسهٔ هنرمند عدد است، مثل <code>12</code> (فهرست: /artists)."
        artist = await repos.artists.get(artist_id)
        return artist if artist is not None else f"هنرمندی با شناسهٔ {artist_id} نیست."

    async def _match(self, raw: str, admin_id: int) -> Reply:
        """D-63: which of an artist's spellings are found word for word when the AI could not
        read a news item (``on``: all, ``off``: none, ``default``: capitalised Latin /
        Cyrillic only)."""
        words = raw.split()
        if not words or len(words) > 2 or (len(words) == 2 and words[1].lower() not in MATCH_WORDS):
            return Reply(MATCH_USAGE)
        now = self._clock.now()
        async with self._db.tx() as repos:
            artist = await self._get(repos, words[0])
            if isinstance(artist, str):
                return Reply(artist)
            modes = match_modes(await repos.settings.get_for_update(REGISTRY_MATCH_KEY, {}))
            if len(words) == 2:
                chosen = MATCH_WORDS[words[1].lower()]
                if chosen == MATCH_DEFAULT:
                    modes.pop(artist.id, None)
                else:
                    modes[artist.id] = chosen
                stored = {str(key): value for key, value in sorted(modes.items())}
                await repos.settings.set(REGISTRY_MATCH_KEY, stored, now)
                await repos.logs.add(
                    "artist_match", now, artist_id=artist.id, mode=chosen, by=admin_id
                )
            mode = modes.get(artist.id, MATCH_DEFAULT)
        return Reply(_match_text(artist, mode))

    async def _alias(self, raw: str, admin_id: int, *, remove: bool) -> Reply:
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            verb = "unalias" if remove else "alias"
            return Reply(f"مثل <code>/artists {verb} 12 Hichkas</code>")
        spelling = _name(parts[1])
        key = name_key(spelling)
        now = self._clock.now()
        async with self._db.tx() as repos:
            artist = await self._get(repos, parts[0])
            if isinstance(artist, str):
                return Reply(artist)
            if remove:
                if key == artist.name_key:
                    return Reply("نام اصلی حذف نمی‌شود؛ برای تغییرش: /artist &lt;id&gt; name …")
                if not await repos.artists.remove_alias(artist.id, key):
                    return Reply("این نوشتار برای این هنرمند ثبت نشده.")
                artist.aliases = [a for a in artist.aliases or [] if name_key(a) != key]
                reply = f"✅ نوشتار «{esc(spelling)}» حذف شد."
            else:
                owner = await repos.artists.alias_owner(artist.scene, key)
                if owner is not None:
                    return Reply(f"این نوشتار مال هنرمند <code>{owner}</code> است.")
                await repos.artists.add_alias(artist, spelling, key, now)
                artist.aliases = [*(artist.aliases or []), spelling][-30:]
                reply = f"✅ «{esc(spelling)}» هم نام {esc(artist.stage_name)} شناخته می‌شود."
            artist.updated_by = admin_id
            artist.updated_at = now
            await repos.logs.add(
                "artist_alias_removed" if remove else "artist_alias_added", now,
                artist_id=artist.id, by=admin_id,
            )  # fmt: skip
        return Reply(reply)

    async def _set(self, raw: str, admin_id: int, key: str, value: str) -> Reply:
        now = self._clock.now()
        async with self._db.tx() as repos:
            artist = await self._get(repos, raw.split()[0] if raw.split() else "")
            if isinstance(artist, str):
                return Reply(artist)
            answer = await self._apply(repos, artist, key, value, now)
            artist.updated_by = admin_id
            artist.updated_at = now
            await repos.logs.add("artist_changed", now, artist_id=artist.id, key=key, by=admin_id)
        return Reply(answer)

    async def _apply(
        self, repos: Repos, artist: Artist, key: str, value: str, now: datetime
    ) -> str:
        """One admin change; raises SettingError (Persian) on a bad value."""
        name = esc(artist.stage_name)
        match key:
            case "verified":
                artist.verified = True
                return f"✅ {name} تأیید شد."
            case "active":
                artist.active = False
                return f"✅ {name} کنار گذاشته شد (دیگر به خبرها وصل نمی‌شود)."
            case "priority":
                artist.news_priority_score = _priority(value)
                return f"✅ اولویت خبری {name}: {fa(artist.news_priority_score)}"
            case "category":
                artist.category = _category(value)
                label = texts.ARTIST_CATEGORY_FA[artist.category]
                return f"✅ دستهٔ {name}: {esc(label)}"
            case "realname":
                artist.original_name = _field(value)
                return f"✅ نام واقعی {name} {_done(artist.original_name)}."
            case "country":
                artist.country = _field(value)
                return f"✅ کشور {name} {_done(artist.country)}."
            case "city":
                artist.city = _field(value)
                return f"✅ شهر {name} {_done(artist.city)}."
            case "link":
                url = value.strip()
                if url in ("-", "حذف"):
                    artist.official_links = []
                    return f"✅ لینک‌های {name} پاک شد."
                if len(url) > 300 or safe_href(url) is None or not url.startswith("http"):
                    raise SettingError("لینک باید با http:// یا https:// شروع شود.")
                artist.official_links = [*(artist.official_links or []), url][-10:]
                return f"✅ لینک رسمی {name} ثبت شد."
            case "name":
                new = _name(value)
                new_key = name_key(new)
                owner = await repos.artists.alias_owner(artist.scene, new_key)
                if owner is not None and owner != artist.id:
                    raise SettingError(f"این نام مال هنرمند {owner} است.")
                if owner is None:
                    await repos.artists.add_alias(artist, new, new_key, now)
                if await repos.artists.by_name_key(artist.scene, new_key) not in (None, artist):
                    raise SettingError("هنرمند دیگری با این نام هست.")
                artist.stage_name = new
                artist.name_key = new_key
                return f"✅ نام هنری: {esc(new)}"
        raise SettingError(f"کلیدهای مجاز: {'، '.join(ARTIST_KEYS)}")

    async def _merge(self, raw: str, admin_id: int) -> Reply:
        parts = raw.split()
        if len(parts) != 2:
            return Reply("مثل <code>/artists merge 15 12</code> (۱۵ در ۱۲ ادغام می‌شود)")
        now = self._clock.now()
        async with self._db.tx() as repos:
            source = await self._get(repos, parts[0])
            target = await self._get(repos, parts[1])
            if isinstance(source, str) or isinstance(target, str):
                return Reply(source if isinstance(source, str) else str(target))
            if source.id == target.id:
                return Reply("یک هنرمند با خودش ادغام نمی‌شود.")
            if source.scene != target.scene:
                return Reply("دو هنرمندِ دو زبانِ مختلف ادغام نمی‌شوند.")
            moved = await repos.artists.move_aliases(source.id, target.id)
            await repos.artists.move_links(source.id, target.id, now)
            spellings = [source.stage_name, *(source.aliases or [])]
            target.aliases = merge_names(target.aliases or [], spellings)[:30]
            target.mentions += source.mentions
            target.updated_by = admin_id
            target.updated_at = now
            source.active = False
            source.updated_by = admin_id
            source.updated_at = now
            await repos.logs.add(
                "artists_merged", now, artist_id=target.id, merged=source.id, aliases=moved,
                by=admin_id,
            )  # fmt: skip
        return Reply(
            f"✅ {esc(source.stage_name)} در <code>{target.id}</code> {esc(target.stage_name)} "
            f"ادغام شد ({fa(moved)} نوشتار، خبرها و آثارش)."
        )

    # ---------------------------------------------------------------- /artist
    async def artist(self, args: str, admin_id: int) -> Reply:
        parts = args.split(maxsplit=2)
        if not parts:
            return Reply(ARTISTS_USAGE)
        if _id(parts[0]) is not None and len(parts) >= 2:  # /artist <id> <key> <value>
            key = parts[1].lower()
            if key not in ARTIST_KEYS:
                return Reply(f"❌ کلیدهای مجاز: {'، '.join(ARTIST_KEYS)}")
            if len(parts) < 3:
                return Reply(f"مثل <code>/artist {esc(parts[0])} {esc(key)} …</code>")
            try:
                return await self._set(parts[0], admin_id, key, parts[2])
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
        async with self._db.tx() as repos:
            artist: Artist | str | None
            if _id(args) is not None:
                artist = await self._get(repos, args)
            else:
                key = name_key(args)
                found = await repos.artists.search(key, 2) if len(key) >= 2 else []
                exact = [a for a in found if a.name_key == key]
                artist = exact[0] if exact else (found[0] if len(found) == 1 else None)
                if artist is None:
                    return Reply(
                        "چند هنرمند پیدا شد؛ با شناسه بخواهید: "
                        + "، ".join(f"<code>{a.id}</code> {esc(a.stage_name)}" for a in found)
                        if found
                        else f"هنرمندی با «{esc(args.strip()[:MAX_NAME])}» پیدا نشد."
                    )
            if isinstance(artist, str):
                return Reply(artist)
            aliases = [a.alias for a in await repos.artists.aliases(artist.id)]
            events = await repos.artists.events(artist.id, MAX_EVENTS_OF_ARTIST)
            albums = await repos.works.of_artist(Album, artist.id, 5)
            tracks = await repos.works.of_artist(Track, artist.id, 5)
            return Reply(self._artist_text(artist, aliases, events, [*albums, *tracks]))

    def _artist_text(
        self,
        artist: Artist,
        aliases: list[str],
        events: list[tuple[Event, str]],
        works: list[Any],
    ) -> str:
        category = texts.ARTIST_CATEGORY_FA.get(artist.category, artist.category)
        state = "تأییدشده ✅" if artist.verified else "پیشنهادی (تأییدنشده)"
        if not artist.active:
            state += " · کنار گذاشته‌شده"
        lines = [
            f"<b>🎤 {esc(artist.stage_name)}</b> — <code>{artist.id}</code>",
            f"وضعیت: {state} · زبان: {esc(artist.scene)} · دسته: {esc(category)}",
            f"اولویت خبری: {fa(artist.news_priority_score)} (فقط ترتیب خبرها) · "
            f"{fa(artist.mentions)} خبر",
            "نوشتارها: " + ("، ".join(esc(a) for a in aliases) or "-"),
        ]
        known = [
            ("نام واقعی", artist.original_name),
            ("کشور", artist.country),
            ("شهر", artist.city),
        ]
        lines += [f"{label}: {esc(value)}" for label, value in known if value]
        if not any(value for _, value in known):
            lines.append("اطلاعات شخصی: ثبت نشده (فقط ادمین ثبت می‌کند)")
        for link in artist.official_links or []:
            lines.append(f'🔗 <a href="{esc(link)}">{esc(truncate(link, 60))}</a>')
        if works:
            lines.append("\n<b>آثار</b>")
            for work in works:
                kind = work.kind
                lines.append(f"• {esc(work.title)} ({esc(kind)}) — {esc(work.status)}")
        if events:
            lines.append("\n<b>خبرها</b>")
            for event, role in events:
                lines.append(
                    f"• <code>{event.id}</code> {status_fa(event.verification)} "
                    f"{esc(truncate(event.title, 70))} — {esc(role)}"
                )
        return "\n".join(lines)

    # ---------------------------------------------------------------- /events, /event
    async def events(self, args: str) -> Reply:
        scene: str | None = None
        if args.strip():
            try:
                scene = parse_language(args.split()[0], self._cfg.languages.codes)
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
        limit = self._cfg.pipeline.intelligence.events_list_limit
        async with self._db.tx() as repos:
            rows = await repos.events.recent(scene, limit)
        if not rows:
            return Reply("هنوز رویدادی نیست (هر خبرِ تازه یک رویداد است).\n" + EVENTS_USAGE)
        lines = ["<b>🗂 رویدادهای اخیر</b> (هر رویداد = یک خبر از چند منبع)"]
        for event in rows:
            published = " · منتشرشده" if event.published_at else ""
            # Phase 4 (D-37, D-38): importance and «🚨» at the end of the line
            weight = f" · اهمیت {fa(event.importance)}" if event.importance is not None else ""
            breaking = " · 🚨" if event.breaking_at else ""
            lines.append(
                f"• <code>{event.id}</code> {status_fa(event.verification)} "
                f"{esc(truncate(event.title, 70))} — {fa(event.member_count)} منبع، "
                f"{fa(event.origin_count)} مستقل{published}{weight}{breaking}"
            )
        lines.append("\nجزئیات: <code>/event &lt;id&gt;</code>")
        return Reply("\n".join(lines))

    async def event(self, args: str, admin_id: int) -> Reply:
        parts = args.split()
        if not parts:
            return Reply(EVENTS_USAGE)
        event_id = _id(parts[0])
        if event_id is None:
            return Reply("شناسهٔ رویداد عدد است، مثل <code>/event 12</code>")
        if len(parts) >= 2 and parts[1].lower() == "split":  # D-52
            if len(parts) != 3:
                return Reply(SPLIT_USAGE)
            return await self._split(event_id, parts[2], admin_id)
        if len(parts) >= 2:
            if parts[1].lower() != "merge" or len(parts) != 3 or _id(parts[2]) is None:
                return Reply(
                    "مثل <code>/event 12 merge 15</code> (۱۵ در ۱۲ ادغام می‌شود) یا "
                    "<code>/event 12 split 1a2b3c4d</code> (آن خبر از ۱۲ جدا می‌شود)"
                )
            return await self._merge_events(event_id, int(parts[2]), admin_id)
        async with self._db.tx() as repos:
            event = await repos.events.get(event_id)
            if event is None:
                return Reply(f"رویدادی با شناسهٔ {event_id} نیست.")
            members = await repos.events.members(event.id)
            statuses: dict[int, str] = {}
            for member in members:
                if member.telegram_post_id is not None:
                    post = await repos.posts.get(member.telegram_post_id)
                    statuses[member.id] = post.processing_status if post else "-"
                elif member.article_id is not None:
                    article = await repos.articles.get(member.article_id)
                    statuses[member.id] = article.status if article else "-"
            claims = await repos.events.claims(event.id)
            entities = await repos.events.entities(event.id)
            names: list[str] = []
            for entity in entities:
                if entity.kind == "artist":
                    artist = await repos.artists.get(entity.entity_id)
                    if artist is not None:
                        flag = "" if artist.verified else "؟"
                        names.append(f"{esc(artist.stage_name)}{flag} ({esc(entity.role)})")
        return Reply(self._event_text(event, members, statuses, claims, names))

    def _event_text(
        self,
        event: Event,
        members: list[Any],
        statuses: dict[int, str],
        claims: list[Any],
        names: list[str],
    ) -> str:
        merged = (
            f"\n↪️ در رویداد <code>{event.merged_into}</code> ادغام شده."
            if event.state == EventState.MERGED.value
            else ""
        )
        lines = [
            f"<b>🗂 رویداد {fa(event.id)}</b> — {status_fa(event.verification)}{merged}",
            f"«{esc(truncate(event.title, 200))}»",
            f"زبان: {esc(event.scene)} · منبع‌ها: {fa(event.member_count)} · مستقل: "
            f"{fa(event.origin_count)} · از {_when(event.first_seen_at)}",
            f"منتشرشده: {_when(event.published_at) if event.published_at else 'هنوز نه'}",
        ]
        lines += importance_lines(event)
        lines.append("\n<b>منبع‌ها</b>")
        for member in members[:MAX_MEMBERS_SHOWN]:
            role = texts.ROLE_FA.get(member.role, member.role)
            linked = texts.LINKED_FA.get(member.linked_by, member.linked_by)
            score = (member.similarity or {}).get("cosine")
            how = f"{linked} {score:.2f}" if isinstance(score, int | float) else linked
            item_id = member.telegram_post_id or member.article_id
            status = texts.STATUS_FA.get(statuses.get(member.id, "-"), statuses.get(member.id, "-"))
            lines.append(
                f"• {esc(role)} · {esc(how)} — {esc(member.source_name)} · "
                f"<code>{short_id(item_id)}</code> · {esc(status)}"
            )
        if len(members) > MAX_MEMBERS_SHOWN:
            lines.append(f"… و {fa(len(members) - MAX_MEMBERS_SHOWN)} منبع دیگر")
        lines.append("\n<b>ادعاها</b>")
        if not claims:
            lines.append("ادعایی استخراج نشده (بدون AI، یا متن ادعای مشخصی نداشت).")
        for claim in claims[:MAX_CLAIMS_SHOWN]:
            main = " (اصلی)" if claim.main else ""
            lines.append(
                f"• {esc(texts.claim_fa(claim.kind, claim.slot))}{main} — "
                f"{status_fa(claim.status)} · اطمینان {fa(claim.confidence)}٪ · "
                f"{fa(claim.origins)} منبع مستقل"
            )
            for version in claim.versions or []:
                sources = "، ".join(version.get("sources") or []) or "-"
                if version.get("key") == "denied":
                    lines.append(f"   ❌ تکذیب — {esc(sources)}")
                elif version.get("value"):
                    lines.append(
                        f"   «{esc(truncate(str(version['value']), 80))}» — {esc(sources)}"
                    )
        if names:
            lines.append("\n<b>هنرمندها</b> (؟ = پیشنهادی)")
            lines.append("، ".join(names))
        lines.append(f"\nادغام با رویداد دیگر: <code>/event {event.id} merge &lt;id&gt;</code>")
        lines.append(f"جدا کردن یک منبع: <code>/event {event.id} split &lt;شناسه&gt;</code>")
        return "\n".join(lines)

    async def _merge_events(self, keep_id: int, other_id: int, admin_id: int) -> Reply:
        if keep_id == other_id:
            return Reply("یک رویداد با خودش ادغام نمی‌شود.")
        now = self._clock.now()
        async with self._db.tx() as repos:
            keep = await repos.events.get_for_update(keep_id)
            other = await repos.events.get_for_update(other_id)
            if keep is None or other is None:
                return Reply("یکی از دو رویداد پیدا نشد.")
            if EventState.MERGED.value in (keep.state, other.state):
                return Reply("رویدادِ ادغام‌شده دوباره ادغام نمی‌شود.")
            if keep.scene != other.scene:
                return Reply("رویدادهای دو زبانِ مختلف ادغام نمی‌شوند.")
            members = await repos.events.members(other.id)
            moved = await repos.events.move_members(other.id, keep.id)
            for member in members:  # the admin said they are the same news
                member.role = MemberRole.DUPLICATE.value
                member.linked_by = LinkedBy.ADMIN.value
            await repos.events.move_entities(other.id, keep.id, now)
            await repos.events.move_claims(other.id, keep.id, now)
            await repos.rap.move_disses(other.id, keep.id)  # Phase 4
            keep.centroid = merge_centroids(
                keep.centroid, keep.embedded_members, other.centroid, other.embedded_members
            )
            keep.embedded_members += other.embedded_members
            keep.member_count += moved
            keep.names = merge_names(keep.names or [], other.names or [])
            keep.categories = merge_names(keep.categories or [], other.categories or [])
            keep.first_seen_at = min(keep.first_seen_at, other.first_seen_at)
            keep.last_seen_at = max(keep.last_seen_at, other.last_seen_at)
            if keep.published_at is None:
                keep.published_at = other.published_at
            keep.updated_at = now
            other.state = EventState.MERGED.value
            other.merged_into = keep.id
            other.member_count = 0
            other.updated_at = now
            settled = None
            if self._events is not None:  # D-55: one lead; what still waits is its duplicate
                settled = await self._events.settle_merge(
                    repos, keep, other, members, admin_id, now
                )
            await repos.logs.add(
                "events_merged", now, event_id=keep.id, merged=other.id, members=moved,
                by=admin_id,
                lead_changed=settled.lead_changed if settled is not None else None,
                duplicates=[r.short for r in settled.duplicates] or None if settled else None,
            )  # fmt: skip
        if self._status is not None:
            await self._status.refresh(keep_id)
        return Reply(merge_reply(keep_id, other_id, moved, settled))

    async def _split(self, event_id: int, raw: str, admin_id: int) -> Reply:
        """D-52: an item that joined the event by mistake gets an event of its own; its
        status stays (a semantic duplicate is published only by an admin's /approve)."""
        if self._events is None:
            return Reply("جدا کردن خبر از رویداد در این اجرا در دسترس نیست.")
        async with self._db.tx() as repos:
            item = await resolve(repos, raw)
        if isinstance(item, str):
            return Reply(item)
        ref = ItemRef.post(item.id) if isinstance(item, TelegramPost) else ItemRef.article(item.id)
        sid = short_id(item.id)
        done = await self._events.split(event_id, ref, admin_id)
        if done.refused is not None or done.new_event is None:
            why = SPLIT_REFUSED.get(done.refused or "missing", SPLIT_REFUSED["missing"])
            return Reply(why.format(n=fa(event_id), event=event_id, label=ref.label_fa, sid=sid))
        if self._status is not None:
            await self._status.refresh(event_id)
            await self._status.refresh(done.new_event)
        lines = [
            f"✅ {ref.label_fa} <code>{sid}</code> از رویداد {fa(event_id)} جدا شد و رویداد "
            f"خودش را دارد: <code>/event {done.new_event}</code>",
            "وضعیت هر دو رویداد دوباره حساب شد؛ خط «📌»ِ منتشرشده پایین نمی‌آید.",
        ]
        if done.status == PostStatus.IGNORED_DUPLICATE.value:  # the same value for articles
            lines.append(
                f"این {ref.label_fa} هنوز «تکراری» مانده و منتشر نمی‌شود؛ برای انتشارش: "
                f"<code>/approve {sid}</code>"
            )
        return Reply("\n".join(lines))
