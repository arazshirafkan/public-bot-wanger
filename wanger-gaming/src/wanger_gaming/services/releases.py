"""The release history of games: written when an item may be published, read by the commands.

Only checked texts that were approved (by the rules or by a human) count, never a rumour. An item
that is withdrawn takes its statement back.
"""

from __future__ import annotations

from collections.abc import Sequence

from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article, BaseTextRow, ReleaseStatement
from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.releases import Change, Statement, date_of, history
from wanger_gaming.domain.stories import StoryRole, game_key

#: these say something about a release even without a date
DATELESS = frozenset({"delay", "cancellation"})


async def record(
    repos: Repositories, config: AppConfig, article: Article, base: BaseTextRow
) -> None:
    await repos.releases.forget(article.id)
    key = game_key(base.game, config.pipeline.stories.game_aliases)
    stated = base.release or article.event_type in DATELESS
    if not key or not stated or article.certainty == Certainty.RUMOR.value:
        return
    source = config.source(article.source_id)
    story = await repos.stories.get(article.story_id)
    disputed = article.story_role == StoryRole.CONTRADICTION.value and any(
        c.get("kind") == "release" for c in (story.contradictions if story else [])
    )
    await repos.releases.replace(
        ReleaseStatement(
            article_id=article.id,
            game=str(base.game)[:200],
            game_key=key,
            event=article.event_type,
            release=base.release,
            platforms=list(base.platforms or []),
            source_name=source.name if source else article.source_id,
            disputed=disputed,
            stated_at=article.effective_at,
        )
    )


def changes(rows: Sequence[ReleaseStatement]) -> list[Change]:
    return history(
        [
            Statement(
                r.article_id,
                r.stated_at,
                r.event,
                date_of(r.release),
                r.source_name,
                tuple(r.platforms or ()),
                r.disputed,
            )
            for r in rows
        ]
    )


async def by_game(
    repos: Repositories, keys: Sequence[str]
) -> list[tuple[str, list[ReleaseStatement], list[Change]]]:
    """(name, statements, changes) per game."""
    grouped: dict[str, list[ReleaseStatement]] = {}
    for row in await repos.releases.of(keys):
        grouped.setdefault(row.game_key, []).append(row)
    return [(rows[-1].game, rows, changes(rows)) for rows in grouped.values()]
