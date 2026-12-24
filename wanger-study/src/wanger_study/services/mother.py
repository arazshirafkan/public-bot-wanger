"""What the channel shows, told to the mother bot: posts, corrections, reminders, calendar, report.

Only what everyone in the channel can read: never a held item, a card, a user or a number of users.
At least once: the cursor moves after a 2xx only, so a batch can come twice; every event has a
stable ``id`` to drop repeats by. History is not sent: the first run starts at that moment.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from wanger_study.config.models import AppConfig
from wanger_study.core.chatref import post_url
from wanger_study.core.mother import MotherBot
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, Notice, PublishedPost
from wanger_study.domain.enums import ReplyKind
from wanger_study.services.context import RunContext

STATE_KEY = "mother.feed"
Cursor = tuple[datetime, int]


class MotherFeed:
    def __init__(self, config: AppConfig, mother: MotherBot | None) -> None:
        self._cfg = config.pipeline.mother
        self._config = config
        self._mother = mother

    async def run(self, repos: Repositories, ctx: RunContext, channel: str) -> dict[str, Any]:
        if self._mother is None or ctx.dry_run or not self._cfg.enabled:
            return {}
        now = ctx.now()
        state = dict(await repos.settings.get(STATE_KEY, {}) or {})
        if not state:
            start = [now.isoformat(), 0]
            await repos.settings.set(STATE_KEY, {"posts": start, "notices": start}, now)
            await repos.commit()
            return {"started": True}
        if state.get("retry_at") and now < datetime.fromisoformat(state["retry_at"]):
            return {"waiting": True}
        limit = self._cfg.batch_size
        posts = await repos.posts.sent_after(channel, _cursor(state["posts"]), limit)
        notices = await repos.notices.sent_after(channel, _cursor(state["notices"]), limit)
        await repos.commit()  # no open transaction while the other side is waited for
        if not posts and not notices:
            return {"events": 0}
        events = [self._post(channel, post, article) for post, article in posts]
        events += [self._notice(channel, notice) for notice in notices]
        result = await self._mother.deliver(events, now)
        if result.ok:
            if posts:
                state["posts"] = _position(posts[-1][0])
            if notices:
                state["notices"] = _position(notices[-1])
            state.update(failures=0, retry_at=None)
        else:
            failures = int(state.get("failures") or 0) + 1
            wait = min(self._cfg.backoff_minutes * 2 ** min(failures - 1, 10), 24 * 60)
            state.update(failures=failures, retry_at=(now + timedelta(minutes=wait)).isoformat())
            await ctx.event(
                repos, "warning", "mother_failed", error=result.error, failures=failures
            )
        await repos.settings.set(STATE_KEY, state, now)
        await repos.commit()
        return {"events": len(events), "ok": result.ok}

    def _post(self, channel: str, post: PublishedPost, article: Article) -> dict[str, Any]:
        source = self._config.source(article.source_id)
        corrected = post.revision > 0 or article.reply_kind == ReplyKind.DEADLINE.value
        return {
            "id": post.idempotency_key,
            "type": "post.corrected" if corrected else "post.published",
            **_shown(channel, post),
            "item": {
                "id": article.id,
                "opportunity": article.opportunity_id,
                "category": article.category,
                "countries": article.countries,
                "levels": article.levels,
                "fields": article.fields,
                "official": source is not None and source.is_official,
                "source": source.name if source else article.source_id,
                "url": article.url,
            },
        }

    @staticmethod
    def _notice(channel: str, notice: Notice) -> dict[str, Any]:
        return {"id": notice.key, "type": f"notice.{notice.kind}", **_shown(channel, notice)}


def _shown(channel: str, row: PublishedPost | Notice) -> dict[str, Any]:
    assert row.sent_at is not None
    return {
        "at": row.sent_at.isoformat(),
        "channel": channel,
        "message_ids": row.message_ids,
        "link": post_url(channel, row.message_ids[0]) if row.message_ids else None,
        "html": row.text or "",
    }


def _cursor(raw: Any) -> Cursor:
    return datetime.fromisoformat(str(raw[0])), int(raw[1])


def _position(row: PublishedPost | Notice) -> list[Any]:
    assert row.sent_at is not None
    return [row.sent_at.isoformat(), row.id]
