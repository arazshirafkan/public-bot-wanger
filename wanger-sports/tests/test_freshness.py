"""Spec B3: first fetch → baseline (never published); old items → stale/expired."""

from __future__ import annotations

from datetime import timedelta

from wanger_sports.domain.enums import ArticleStatus
from wanger_sports.domain.freshness import on_ingest, too_old

from .conftest import NOW


def test_first_fetch_is_baseline_whatever_the_date() -> None:
    status, _ = on_ingest(NOW, NOW, first_fetch=True, max_age_hours=6)
    assert status is ArticleStatus.BASELINE


def test_old_items_are_stale() -> None:
    assert on_ingest(NOW - timedelta(hours=7), NOW, first_fetch=False, max_age_hours=6)[0] is (
        ArticleStatus.STALE
    )
    assert on_ingest(NOW - timedelta(hours=5), NOW, first_fetch=False, max_age_hours=6)[0] is (
        ArticleStatus.NEW
    )


def test_too_old_at_publish_time() -> None:
    assert too_old(NOW - timedelta(hours=6, seconds=1), NOW, 6)
    assert not too_old(NOW - timedelta(hours=5), NOW, 6)
