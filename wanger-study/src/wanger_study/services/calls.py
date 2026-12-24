"""The open calls readers were told about: the base of reminders, calendar, report and search.

Only what is on the channel, and only while its date is not in doubt:
- one item per opportunity, the institution's own first, then the newest;
- an item that another post corrected gives way to that post;
- an item whose correction still waits for the owner is ``disputed``: nobody is reminded of a date
  that may be wrong.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from wanger_study.config.models import AppConfig
from wanger_study.core.chatref import post_url
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, PublishedPost, Summary
from wanger_study.domain.deadlines import Deadline, DeadlineSet
from wanger_study.services.opportunities import WAITING
from wanger_study.services.posts import PostBuilder

MAX_CALLS = 1000


@dataclass(frozen=True, slots=True)
class Call:
    article: Article
    post: PublishedPost  # the first post of this item (what a reminder answers)
    summary: Summary | None
    deadlines: DeadlineSet
    title: str
    channel_url: str | None
    disputed: bool

    @property
    def key(self) -> str:
        """The same for every item of one opportunity."""
        if self.article.opportunity_id is not None:
            return f"o{self.article.opportunity_id}"
        return f"a{self.article.id}"

    def open(self, now: datetime) -> list[Deadline]:
        return self.deadlines.open(now)

    def available(self, now: datetime) -> bool:
        """Not known to be over. An unclear or missing date is shown as what it is."""
        return not self.deadlines.expired(now)


class CallService:
    def __init__(self, config: AppConfig, posts: PostBuilder) -> None:
        self._cfg = config
        self._posts = posts

    async def published(self, repos: Repositories, channel_key: str) -> list[Call]:
        """Newest post first. ``channel_key``: ``telegram_chat_id`` of the channel."""
        categories = [c.id for c in self._cfg.categories.categories if c.opportunity]
        rows = await repos.articles.on_channel(channel_key, categories, MAX_CALLS)
        answers = await repos.articles.deadline_answers([a.id for a, _ in rows])
        corrected = {
            a.reply_to_id for a in answers if a.id != a.reply_to_id and a.status == "published"
        }
        disputed = {a.reply_to_id for a in answers if a.status in WAITING}
        best: dict[str, tuple[Article, PublishedPost]] = {}
        for article, post in rows:
            if article.id in corrected:
                continue
            key = f"o{article.opportunity_id}" if article.opportunity_id else f"a{article.id}"
            if key not in best or (self._official(article) and not self._official(best[key][0])):
                best[key] = article, post
        chosen = sorted(best.values(), key=lambda pair: -pair[1].id)
        return await self._calls(repos, chosen, channel_key, disputed)

    async def _calls(
        self,
        repos: Repositories,
        rows: Sequence[tuple[Article, PublishedPost]],
        channel_key: str,
        disputed: set[int | None],
    ) -> list[Call]:
        deadlines = await repos.deadlines.current_of([a.id for a, _ in rows])
        summaries = await repos.summaries.many([a.summary_id for a, _ in rows if a.summary_id])
        calls = []
        for article, post in rows:
            summary = summaries.get(article.summary_id or 0)
            ids = post.message_ids
            calls.append(
                Call(
                    article=article,
                    post=post,
                    summary=summary,
                    deadlines=deadlines.get(article.id, DeadlineSet()),
                    title=self._posts.title(article, summary),
                    channel_url=post_url(channel_key, ids[0]) if ids else None,
                    disputed=article.id in disputed,
                )
            )
        return calls

    def _official(self, article: Article) -> bool:
        source = self._cfg.source(article.source_id)
        return source is not None and source.is_official
