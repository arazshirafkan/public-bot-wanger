"""Flood and staleness protection, as pure decisions.

- A source's FIRST successful fetch (a new bot, or a source just added) only records what is
  already in the feed: every item becomes ``baseline`` and is never published.
- An item older than ``max_article_age_hours`` is ``stale`` when first seen and ``expired`` if
  it grows that old while waiting in the queue. It is never published.
- An undated item takes its fetch time (the first time we saw it).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from wanger_study.domain.deadlines import DeadlineSet
from wanger_study.domain.enums import VISA_CATEGORY, ArticleStatus


def on_ingest(
    effective_at: datetime, now: datetime, *, first_fetch: bool, max_age_hours: float
) -> tuple[ArticleStatus, str | None]:
    if first_fetch:
        return ArticleStatus.BASELINE, "first fetch of this source: marked seen, not published"
    if effective_at < now - timedelta(hours=max_age_hours):
        return ArticleStatus.STALE, f"older than {max_age_hours:g}h when first seen"
    return ArticleStatus.NEW, None


def too_old(effective_at: datetime, now: datetime, max_age_hours: float) -> bool:
    return effective_at < now - timedelta(hours=max_age_hours)


def deadline_passed(category: str | None, deadlines: DeadlineSet, now: datetime) -> bool:
    """An opportunity whose every deadline is over. A visa rule is news after its date as well."""
    return category != VISA_CATEGORY and deadlines.expired(now)
