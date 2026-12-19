"""INSIGHTS (Phase 5, spec C6): trending entities (with admin alerts), transfer sagas, story
timelines and related news. Reads what the earlier phases stored; no AI call, no network.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from wanger_sports.adapters.telegram.client import TelegramError
from wanger_sports.config.models import AppConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.db.tables import Article, StoryCluster, TrendingTopic
from wanger_sports.domain import recommend as rec
from wanger_sports.domain.matches import fa, tehran_time
from wanger_sports.domain.stories import CLAIM_FA
from wanger_sports.domain.text import normalize_for_match, truncate
from wanger_sports.domain.transfer import LEVEL_FA
from wanger_sports.domain.trending import Mention, SagaStep, Trend, saga_path, trends
from wanger_sports.formatting.telegram_html import esc, link
from wanger_sports.formatting.templates_fa import contradiction_line
from wanger_sports.services.context import RunContext

KIND_FA = {"player": "بازیکن", "team": "تیم", "coach": "مربی"}
TIMELINE_FA = {
    "first_report": "اولین گزارش",
    "published": "منتشر شد",
    "support": "تأیید از منبع دیگر",
    "update": "به‌روزرسانی",
    "contradiction": "گزارش متفاوت",
    "lead": "گزارش اصلی",
    "new_lead": "گزارش اصلی تازه",
}
RELATED_DAYS = 7


@dataclass(slots=True)
class TrendingReport:
    trends: int = 0
    alerts: int = 0
    skipped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"trends": self.trends, "alerts": self.alerts, "skipped": self.skipped}


def mentions_of(article: Article) -> list[Mention]:
    story = str(article.story_id) if article.story_id else f"a{article.id}"
    out: list[Mention] = []
    for kind, names in (
        ("player", article.players or []),
        ("team", article.teams or []),
        ("coach", article.coaches or []),
    ):
        for name in names:
            key = normalize_for_match(str(name))
            if len(key) >= 3:
                out.append(Mention(article.effective_at, key, str(name), kind, story))
    return out


async def name_fa(repos: Repositories, original: str) -> str:
    row = await repos.glossary.by_key(normalize_for_match(original))
    return row.name_fa if row is not None else original


class InsightsService:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._t = config.pipeline.trending

    async def current_trends(self, repos: Repositories, now: datetime) -> list[Trend]:
        window = max(self._t.windows_minutes) if self._t.windows_minutes else 120
        since = now - timedelta(hours=self._t.baseline_hours) - timedelta(minutes=window)
        mentions = [m for a in await repos.trending.mentions_since(since) for m in mentions_of(a)]
        return trends(
            mentions,
            now,
            windows_minutes=self._t.windows_minutes,
            baseline_hours=self._t.baseline_hours,
            min_count=self._t.min_count,
            min_ratio=self._t.min_ratio,
        )

    async def run_trending(self, repos: Repositories, ctx: RunContext) -> TrendingReport:
        report = TrendingReport()
        if not self._t.enabled:
            report.skipped = "disabled"
            return report
        now = ctx.now()
        found = await self.current_trends(repos, now)
        report.trends = len(found)
        every = timedelta(hours=self._t.alert_every_hours)
        to_alert: list[tuple[TrendingTopic, Trend]] = []
        for trend in found:
            row = await repos.trending.add(
                TrendingTopic(
                    key=trend.key,
                    name=trend.name,
                    kind=trend.kind,
                    window_minutes=trend.window_minutes,
                    count=trend.count,
                    baseline=trend.baseline,
                    ratio=trend.ratio,
                    detected_at=now,
                )
            )
            last = await repos.trending.last_alert(trend.key)
            if self._t.alerts and (last is None or now - last >= every):
                to_alert.append((row, trend))
        for row, trend in to_alert[: self._t.max_alerts_per_run]:
            if await self._alert(repos, ctx, trend):
                if not ctx.dry_run:
                    row.alerted_at = now
                report.alerts += 1
        await repos.commit()
        return report

    async def _alert(self, repos: Repositories, ctx: RunContext, trend: Trend) -> bool:
        text = (
            f"📈 <b>ترند</b>: {esc(await name_fa(repos, trend.name))} ({esc(trend.name)})\n"
            f"{esc(KIND_FA.get(trend.kind, trend.kind))} · {fa(trend.count)} خبر در "
            f"{fa(trend.window_minutes)} دقیقهٔ اخیر (معمولاً {fa(round(trend.baseline, 1))})\n"
            "/trending برای فهرست کامل"
        )
        recipients = sorted({*ctx.admin_ids, *([ctx.owner_id] if ctx.owner_id else [])})
        if ctx.dry_run or ctx.bot is None:
            ctx.out(f"--- [trend alert → admins] ---\n{text}\n")
            return True
        sent = False
        for admin in recipients:
            with contextlib.suppress(TelegramError):
                await ctx.bot.call(
                    "sendMessage",
                    {"chat_id": admin, "text": text, "parse_mode": "HTML"},
                )
                sent = True
        return sent

    # ------------------------------------------------------------------ commands
    async def trending_text(self, repos: Repositories, now: datetime) -> str:
        rows = await repos.trending.recent(now - timedelta(hours=2))
        if not rows:
            return "فعلاً ترندی دیده نمی‌شود."
        lines = ["📈 <b>ترندهای اخیر</b>"]
        for r in rows:
            lines.append(
                f"• {esc(await name_fa(repos, r.name))} ({esc(KIND_FA.get(r.kind, r.kind))}) · "
                f"{fa(r.count)} خبر در {fa(r.window_minutes)} دقیقه · ×{fa(round(r.ratio, 1))}"
            )
        return "\n".join(lines)

    async def transfers_text(self, repos: Repositories, now: datetime, player: str) -> str:
        key = normalize_for_match(player)
        if key:
            rows = await repos.intel.transfers(player_key=key, limit=30)
            if not rows:
                return f"نقل‌وانتقالی برای «{esc(player)}» ثبت نشده."
            steps = [_step(r) for r in rows]
            lines = [
                f"🔄 <b>پروندهٔ نقل‌وانتقال {esc(await name_fa(repos, rows[0].player))}</b>",
                saga_path(steps),
            ]
            for r in sorted(rows, key=lambda x: x.reported_at):
                club = f" → {esc(r.potential_club)}" if r.potential_club else ""
                lines.append(
                    f"• {fa(r.reported_at.date().isoformat())} {tehran_time(r.reported_at)} · "
                    f"{esc(LEVEL_FA.get(r.level, r.level))}{club} · {esc(r.source_id)}"
                )
            return "\n".join(lines)
        rows = await repos.intel.transfers(since=now - timedelta(days=7), limit=200)
        if not rows:
            return "در هفتهٔ اخیر نقل‌وانتقالی ثبت نشده."
        by_player: dict[str, list[Any]] = {}
        for r in rows:
            by_player.setdefault(r.player_key, []).append(r)
        lines = ["🔄 <b>نقل‌وانتقالات هفتهٔ اخیر</b>"]
        ordered = sorted(
            by_player.values(), key=lambda rs: -max(r.reported_at.timestamp() for r in rs)
        )
        for group in ordered[:15]:
            latest = max(group, key=lambda r: r.reported_at)
            path = saga_path(
                [
                    SagaStep(r.reported_at, r.level, r.transfer_type, r.potential_club, r.source_id)
                    for r in group
                ]
            )
            club = f" → {esc(latest.potential_club)}" if latest.potential_club else ""
            lines.append(f"• {esc(await name_fa(repos, latest.player))}{club} {path}")
        lines.append("\nجزئیات: /transfers نام بازیکن")
        return "\n".join(lines)

    async def story_text(self, repos: Repositories, story_id: int) -> str:
        story = await repos.stories.get(story_id)
        if story is None:
            return "داستانی با این شماره نیست."
        lines = [
            f"🧵 <b>داستان #{fa(story.id)}</b>: {esc(truncate(story.title, 120))}",
            f"منابع مستقل: {fa(story.independent_sources)} · گزارش‌ها: {fa(len(story.reports))}"
            + (f" · اطمینان: {fa(story.confidence_score)}" if story.confidence_score else ""),
        ]
        if story.contradictions:
            lines.append("⚠️ <b>گزارش‌های متفاوت</b>")
            lines.extend(f"• {esc(contradiction_line(c))}" for c in story.contradictions[:5])
        lines.append("<b>روند</b>")
        for event in story.timeline[-15:]:
            at = datetime.fromisoformat(str(event.get("at")))
            source = f" · {esc(str(event['source']))}" if event.get("source") else ""
            kind = str(event.get("kind"))
            lines.append(f"• {tehran_time(at)} {esc(TIMELINE_FA.get(kind, kind))}{source}")
        claims = await repos.claims.for_story(story.id)
        if claims:
            lines.append("<b>ادعاها</b>")
            for c in claims[:6]:
                lines.append(
                    f"• {esc(truncate(c.text, 100))} — {esc(CLAIM_FA.get(c.status, c.status))}"
                    f" ({fa(c.origins)} منبع)"
                )
        return "\n".join(lines)

    # ------------------------------------------------------------------ related news
    async def related(
        self, repos: Repositories, story: StoryCluster, now: datetime, limit: int = 2
    ) -> list[tuple[str, str]]:
        """Published stories that share a player (transfer saga) or ≥ 2 names: (title, url)."""
        names = set(story.names or ())
        found: list[tuple[int, StoryCluster]] = []
        for other in await repos.stories.published_since(now - timedelta(days=RELATED_DAYS)):
            if other.id == story.id:
                continue
            shared = len(names & set(other.names or ()))
            same_player = bool(story.player_key) and story.player_key == other.player_key
            if same_player or shared >= 2:
                found.append((shared + (10 if same_player else 0), other))
        out: list[tuple[str, str]] = []
        for _, other in sorted(found, key=lambda x: (-x[0], -x[1].id))[:limit]:
            lead = await repos.articles.get(other.lead_article_id)
            if lead is not None:
                out.append((other.title, lead.url))
        return out

    # ------------------------------------------------------------------ recommendation (Phase 7)
    async def recommend(
        self,
        repos: Repositories,
        now: datetime,
        *,
        story_id: int | None = None,
        names: str = "",
        limit: int = 5,
    ) -> list[rec.Recommendation]:
        """Published stories of the last 14 days that share names with a story or with the
        names an admin typed (``domain/recommend.py``)."""
        seed: set[str] = set()
        exclude: list[int] = []
        if story_id is not None:
            story = await repos.stories.get(story_id)
            if story is None:
                return []
            seed |= set(story.names or ())
            exclude.append(story.id)
        if names.strip():
            seed |= {normalize_for_match(n) for n in names.split(",") if n.strip()}
        if not seed:
            return []
        candidates = []
        for other in await repos.stories.published_since(now - timedelta(days=14)):
            lead = await repos.articles.get(other.lead_article_id)
            candidates.append(
                rec.Candidate(
                    story_id=other.id,
                    title=other.title,
                    names=frozenset(other.names or ()),
                    importance=other.importance_score or 0,
                    last_updated=other.last_updated,
                    url=lead.url if lead is not None else None,
                )
            )
        return rec.recommend(seed, candidates, now, exclude=exclude, limit=limit)

    async def recommend_text(self, repos: Repositories, now: datetime, args: str) -> str:
        arg = args.strip()
        story_id = int(arg.lstrip("#")) if arg.lstrip("#").isdigit() else None
        found = await self.recommend(
            repos, now, story_id=story_id, names="" if story_id is not None else arg
        )
        if not arg:
            return "یک شمارهٔ داستان یا نام لازم است: /recommend N یا /recommend Kane, Bayern"
        if not found:
            return "خبر منتشرشدهٔ مرتبطی در ۱۴ روز اخیر نیست."
        lines = ["🧭 <b>پیشنهاد خبرهای مرتبط</b>"]
        for r in found:
            title = truncate(r.candidate.title, 90)
            shown = link(r.candidate.url, title) if r.candidate.url else esc(title)
            lines.append(f"• #{fa(r.candidate.story_id)} {shown}")
        return "\n".join(lines)


def _step(r: Any) -> SagaStep:
    return SagaStep(r.reported_at, r.level, r.transfer_type, r.potential_club, r.source_id)


def related_lines(items: list[tuple[str, str]]) -> list[str]:
    return [f"📎 {link(url, truncate(title, 80))}" for title, url in items]
