"""Phase 4 admin commands (spec §11; docs/DECISIONS.md D-37 … D-41), replies in Persian:

- ``/trending [زبان] [ساعت]`` — names talked about far more than usual (window 1–168 h);
- ``/timeline <هنرمند> [روز]`` — the artist's news in time order (Artist Timeline);
- ``/releases [زبان]``, ``/release <a12 | t7>`` — release intelligence, every field with its
  status and sources (a reported date stays «گزارش»);
- ``/disses [زبان]``, ``/beef <هنرمند> [| هنرمند دوم]`` — the diss timeline; a diss is
  «تأییدنشده» (Unconfirmed) unless its own claim is official or confirmed.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.channels import Reply
from wanger_rapnews.bot.intel import MAX_NAME, _id, fa, status_fa
from wanger_rapnews.channel_settings import SettingError, parse_language
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.core.text import truncate
from wanger_rapnews.enums import EntityKind
from wanger_rapnews.intelligence.rap import TrendService
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.similarity import name_key
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Album, Artist, Diss, Event, Track
from wanger_rapnews.storage.repositories import Repos

MAX_TIMELINE = 30
MAX_DAYS = 365
DEFAULT_DAYS = 90
MAX_HOURS = 168
_LATIN = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")

RAP_USAGE = (
    "<b>🎤 هوش رپ (فاز ۴)</b>\n"
    "/trending [زبان] [ساعت] — نام‌هایی که بیش از معمول درباره‌شان خبر هست\n"
    "/timeline &lt;id یا نام هنرمند&gt; [روز] — خبرهای یک هنرمند به ترتیب زمان\n"
    "/releases [زبان] — انتشارهای اخیر · /release &lt;a12 یا t7&gt; — جزئیات یک اثر\n"
    "/disses [زبان] — دیس‌ها و بیف‌های اخیر\n"
    "/beef &lt;هنرمند&gt; [| هنرمند دوم] — دیس‌های یک هنرمند یا میان دو هنرمند"
)


def _number(raw: str, low: int, high: int, what: str) -> int:
    value = raw.strip().translate(_LATIN)
    if not value.isdigit() or not low <= int(value) <= high:
        raise SettingError(f"{what} عددی از {fa(low)} تا {fa(high)} است.")
    return int(value)


def work_ref(work: Album | Track) -> str:
    return f"{'a' if isinstance(work, Album) else 't'}{work.id}"


def _line_icon(event: Event) -> str:
    return status_fa(event.verification).split(" ", 1)[0] if event.verification else "▫️"


async def find_artist(repos: Repos, raw: str) -> Artist | str:
    """An artist by id or by any spelling of the name (a Persian message when not found)."""
    raw = raw.strip()
    artist_id = _id(raw)
    if artist_id is not None:
        artist = await repos.artists.get(artist_id)
        return artist if artist is not None else f"هنرمندی با شناسهٔ {artist_id} نیست."
    key = name_key(raw)
    if len(key) < 2:
        return "نام یا شناسهٔ هنرمند را بنویسید (فهرست: /artists)."
    found = await repos.artists.search(key, 5)
    exact = [a for a in found if a.name_key == key]
    if exact:
        return exact[0]
    if len(found) == 1:
        return found[0]
    if found:
        return "چند هنرمند پیدا شد؛ با شناسه بخواهید: " + "، ".join(
            f"<code>{a.id}</code> {esc(a.stage_name)}" for a in found
        )
    return f"هنرمندی با «{esc(raw[:MAX_NAME])}» پیدا نشد."


class RapAdmin:
    def __init__(
        self, db: Database, cfg: AppConfig, clock: Clock, trends: TrendService | None = None
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._trends = trends

    def _scene(self, raw: str) -> str | None:
        return parse_language(raw, self._cfg.languages.codes) if raw else None

    # ---------------------------------------------------------------- /trending
    async def trending(self, args: str) -> Reply:
        cfg = self._cfg.pipeline.trending
        if not cfg.enabled or self._trends is None:
            return Reply("ترندها خاموش است (<code>trending.enabled</code>).")
        scene = self._cfg.languages.default
        hours: float = cfg.window_hours
        try:
            for part in args.split()[:2]:
                if part.translate(_LATIN).isdigit():
                    hours = _number(part, 1, MAX_HOURS, "ساعت")
                else:
                    scene = parse_language(part, self._cfg.languages.codes)
        except SettingError as exc:
            return Reply(f"❌ {esc(str(exc))}")
        async with self._db.tx() as repos:
            found = await self._trends.compute(repos, scene, hours)
            names = await repos.rap.entity_names([t.key for t in found])
            artist_ids = [t.key[1] for t in found if t.key[0] == EntityKind.ARTIST.value]
            artists = await repos.rap.artists(artist_ids)
        head = f"<b>🔥 ترندها</b> ({esc(scene)}، {fa(int(hours))} ساعت اخیر در برابر "
        head += f"{fa(int(cfg.baseline_days))} روزِ قبلش)"
        if not found:
            return Reply(
                head + "\nچیزی بیش از معمول نیست. (ترند از نام‌هایی ساخته می‌شود که AI در "
                "خبرها پیدا کرده؛ بدون AI ترندی نیست.)"
            )
        lines = [head]
        for rank, trend in enumerate(found, start=1):
            kind, entity_id = trend.key
            name = names.get(trend.key, "-")
            artist = artists.get(entity_id) if kind == EntityKind.ARTIST.value else None
            flag = "؟" if artist is not None and not artist.verified else ""
            lines.append(
                f"{fa(rank)}. {esc(name)}{flag} ({texts.ENTITY_KIND_FA.get(kind, kind)}) — "
                f"{fa(trend.mentions)} منبع مستقل، معمول {trend.baseline:g} · ×{trend.score:g}"
                f" · رویدادها: {', '.join(str(e) for e in trend.events[:5])}"
            )
        lines.append("\n؟ = نام پیشنهادی (تأییدنشده) · جزئیات رویداد: /event &lt;id&gt;")
        return Reply("\n".join(lines))

    # ---------------------------------------------------------------- /timeline
    async def timeline(self, args: str) -> Reply:
        raw = args.strip()
        if not raw:
            return Reply(RAP_USAGE)
        days = DEFAULT_DAYS
        parts = raw.rsplit(maxsplit=1)
        if len(parts) == 2 and parts[1].translate(_LATIN).isdigit() and _id(parts[0]) is not None:
            try:
                days = _number(parts[1], 1, MAX_DAYS, "روز")
            except SettingError as exc:
                return Reply(f"❌ {esc(str(exc))}")
            raw = parts[0]
        since = self._clock.now() - timedelta(days=days)
        async with self._db.tx() as repos:
            artist = await find_artist(repos, raw)
            if isinstance(artist, str):
                return Reply(artist)
            rows = await repos.rap.timeline(artist.id, since, MAX_TIMELINE)
            disses = {d.event_id: d for d in await repos.rap.disses(None, [artist.id], 100)}
        flag = "" if artist.verified else " (پیشنهادی، تأییدنشده)"
        lines = [
            f"<b>🕰 خط زمانی {esc(artist.stage_name)}</b>{flag} — {fa(days)} روز اخیر",
            "(اولویت خبری فقط ترتیب خبرهاست، نه ارزش هنری)",
        ]
        if not rows:
            lines.append("در این مدت خبری از این هنرمند نیست.")
            return Reply("\n".join(lines))
        for event, role in rows:
            marks = [_line_icon(event)]
            if event.breaking_at:
                marks.append("🚨")
            if event.id in disses:
                marks.append("⚔️")
            weight = f" · اهمیت {fa(event.importance)}" if event.importance is not None else ""
            lines.append(
                f"• {event.first_seen_at:%Y-%m-%d} {' '.join(marks)} "
                f"{esc(truncate(event.title, 70))} — {esc(texts.ENTITY_ROLE_FA.get(role, role))}"
                f"{weight} · /event {event.id}"
            )
        return Reply("\n".join(lines))

    # ---------------------------------------------------------------- /releases, /release
    async def releases(self, args: str) -> Reply:
        try:
            scene = self._scene(args.split()[0]) if args.split() else None
        except SettingError as exc:
            return Reply(f"❌ {esc(str(exc))}")
        limit = self._cfg.pipeline.releases.releases_list_limit
        async with self._db.tx() as repos:
            works = await repos.rap.recent_works(scene, limit)
            artists = await repos.rap.artists([w.artist_id for w in works if w.artist_id])
        if not works:
            return Reply("هنوز اثری در خبرها پیدا نشده (آثار را AI از متن خبرها پیدا می‌کند).")
        lines = ["<b>💿 انتشارهای اخیر</b>"]
        for work in works:
            artist = artists.get(work.artist_id) if work.artist_id else None
            by = f" — {esc(artist.stage_name)}" if artist is not None else ""
            when = f" · {work.release_date:%Y-%m-%d}" if work.release_date else ""
            lines.append(
                f"• <code>{work_ref(work)}</code> {texts.WORK_KIND_FA.get(work.kind, work.kind)} "
                f"«{esc(truncate(work.title, 60))}»{by} · "
                f"{texts.RELEASE_STATUS_FA.get(work.status, work.status)}{when}"
            )
        lines.append("\nجزئیات: <code>/release a12</code> (a = آلبوم، t = آهنگ)")
        return Reply("\n".join(lines))

    async def release(self, args: str) -> Reply:
        raw = args.strip().lower()
        table: type[Album] | type[Track] | None = (
            Album if raw.startswith("a") else Track if raw.startswith("t") else None
        )
        work_id = _id(raw[1:]) if table is not None else None
        if table is None or work_id is None:
            return Reply(
                "مثل <code>/release a12</code> (آلبوم) یا <code>/release t7</code> (آهنگ)."
            )
        async with self._db.tx() as repos:
            work = await repos.works.get(table, work_id)
            if work is None:
                return Reply("چنین اثری نیست. فهرست: /releases")
            artist = await repos.artists.get(work.artist_id) if work.artist_id else None
        return Reply(self._release_text(work, artist))

    def _release_text(self, work: Album | Track, artist: Artist | None) -> str:
        facts: dict[str, Any] = work.facts or {}
        fields: dict[str, list[dict[str, Any]]] = facts.get("fields") or {}
        lines = [
            f"<b>💿 {texts.WORK_KIND_FA.get(work.kind, work.kind)} «{esc(work.title)}»</b>",
            f"هنرمند: {esc(artist.stage_name) if artist else '-'} · وضعیت: "
            f"{texts.RELEASE_STATUS_FA.get(work.status, work.status)}",
        ]
        if work.release_date:
            lines.append(f"تاریخ انتشار: {work.release_date:%Y-%m-%d}")
        if work.official_url:
            lines.append(f"لینک رسمی: {esc(work.official_url)}")
        lines.append("\n<b>آنچه منبع‌ها گفته‌اند</b> (هر مورد با وضعیت خودش)")
        if not fields:
            lines.append("جزئیاتی از انتشار در خبرها نیامده.")
        for name, versions in fields.items():
            label = texts.RELEASE_FIELD_FA.get(name, name)
            for version in versions[:6]:
                value = str(version.get("value") or "-")
                if name == "status":
                    value = texts.RELEASE_STATUS_FA.get(value, value)
                sources = "، ".join(version.get("sources") or []) or "-"
                lines.append(
                    f"• {esc(label)}: «{esc(truncate(value, 80))}» — "
                    f"{status_fa(version.get('status'))} · {esc(sources)}"
                )
        evidence = facts.get("evidence") or []
        events = sorted({int(e["event"]) for e in evidence if e.get("event")})
        if events:
            lines.append("\nرویدادها: " + "، ".join(f"/event {e}" for e in events[:8]))
        return "\n".join(lines)

    # ---------------------------------------------------------------- /disses, /beef
    async def disses(self, args: str) -> Reply:
        try:
            scene = self._scene(args.split()[0]) if args.split() else None
        except SettingError as exc:
            return Reply(f"❌ {esc(str(exc))}")
        async with self._db.tx() as repos:
            rows = await repos.rap.disses(scene, (), self._cfg.pipeline.disses.list_limit)
            lines = await self._diss_lines(repos, rows)
        if not rows:
            return Reply("دیس یا بیفی در خبرها گزارش نشده.")
        return Reply("\n".join(["<b>⚔️ دیس‌ها و بیف‌های اخیر</b>", *lines, _DISS_NOTE]))

    async def beef(self, args: str) -> Reply:
        raw = args.strip()
        if not raw:
            return Reply(RAP_USAGE)
        if "|" in raw:
            names = [p.strip() for p in raw.split("|", 1)]
        else:
            parts = raw.split()
            names = parts if len(parts) == 2 and all(_id(p) is not None for p in parts) else [raw]
        async with self._db.tx() as repos:
            found: list[Artist] = []
            for name in names:
                artist = await find_artist(repos, name)
                if isinstance(artist, str):
                    return Reply(artist)
                found.append(artist)
            if len(found) == 2 and found[0].id == found[1].id:
                found = found[:1]
            rows = await repos.rap.disses(None, [a.id for a in found], 100)
            rows.reverse()  # a timeline: oldest first
            lines = await self._diss_lines(repos, rows)
        who = " و ".join(esc(a.stage_name) for a in found)
        if not rows:
            return Reply(f"میان {who} دیس یا بیفی گزارش نشده." if len(found) == 2 else
                         f"دیس یا بیفی از {who} گزارش نشده.")  # fmt: skip
        return Reply("\n".join([f"<b>⚔️ خط زمانی دیس — {who}</b>", *lines, _DISS_NOTE]))

    async def _diss_lines(self, repos: Repos, rows: list[Diss]) -> list[str]:
        ids = [i for d in rows for i in (d.from_artist_id, d.to_artist_id) if i]
        artists = await repos.rap.artists(ids)
        out: list[str] = []
        for diss in rows:
            src = artists.get(diss.from_artist_id) if diss.from_artist_id else None
            dst = artists.get(diss.to_artist_id) if diss.to_artist_id else None
            track = await repos.works.get(Track, diss.track_id) if diss.track_id else None
            title = f" «{esc(truncate(track.title, 40))}»" if track is not None else ""
            out.append(
                f"• {diss.first_seen_at:%Y-%m-%d} {esc(src.stage_name if src else '؟')} ← "
                f"{texts.DISS_KIND_FA.get(diss.kind, diss.kind)}{title} → "
                f"{esc(dst.stage_name if dst else '؟')} · "
                f"{texts.DISS_STATUS_FA.get(diss.status, diss.status)} "
                f"({status_fa(diss.line)}، {fa(diss.origins)} منبع) · /event {diss.event_id}"
            )
        return out


_DISS_NOTE = (
    "\nدیس فقط وقتی ثبت می‌شود که منبعی صریحاً بگوید؛ بدون منبع کافی «تأییدنشده» است. "
    "؟ = منبع طرف را نام نبرده."
)
