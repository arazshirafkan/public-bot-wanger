"""Duplicates (spec §7): exact (content hash) and near (64-bit SimHash) — semantic in Phase 3.

The exact hash covers the normalized words and the media's ``file_unique_id``s, so the same
photo with the same text is one post, whoever posts it. A wrong "duplicate" hides news, so the
near threshold is strict (docs/DECISIONS.md D-11) and an admin can still publish one
(``/approve``).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from wanger_rapnews.config.models import DedupConfig
from wanger_rapnews.core.fingerprint import from_signed64, hamming, simhash64, to_signed64
from wanger_rapnews.processing.normalize import tokens
from wanger_rapnews.storage.repositories import Repos


@dataclass(frozen=True, slots=True)
class Fingerprint:
    content_hash: str | None
    simhash: int | None  # signed (BIGINT column)
    token_count: int
    normalized_text: str


def fingerprint(
    text: str, media_ids: Sequence[str], *, drop: Iterable[str], cfg: DedupConfig
) -> Fingerprint:
    words = tokens(text, drop=drop)
    normalized = " ".join(words)
    media = ",".join(sorted(m for m in media_ids if m))
    content_hash = None
    if normalized or media:
        digest = hashlib.sha256(f"{normalized}\n{media}".encode()).hexdigest()
        content_hash = f"sha256:{digest}"
    simhash = None
    if len(words) >= cfg.min_tokens:
        simhash = to_signed64(simhash64(words, cfg.shingle_size))
    return Fingerprint(content_hash, simhash, len(words), normalized)


@dataclass(frozen=True, slots=True)
class DuplicateMatch:
    level: str  # exact | near
    of: uuid.UUID
    distance: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {"level": self.level, "of": str(self.of), "distance": self.distance}


async def find_duplicate(
    repos: Repos,
    post_id: uuid.UUID,
    fp: Fingerprint,
    now: datetime,
    cfg: DedupConfig,
    scene: str | None = None,
) -> DuplicateMatch | None:
    """``scene`` (Phase 2, D-26): only among posts for the same destination language ("never
    twice" is per channel)."""
    since = now - timedelta(days=cfg.window_days)
    if fp.content_hash is not None:
        same = await repos.posts.exact_match(fp.content_hash, since, post_id, scene)
        if same is not None:
            return DuplicateMatch("exact", same.duplicate_of or same.id, 0)
    if cfg.near_enabled and fp.simhash is not None:
        mine = from_signed64(fp.simhash)
        best: tuple[int, uuid.UUID] | None = None
        candidates = await repos.posts.near_candidates(since, post_id, cfg.max_candidates, scene)
        for cand in candidates:
            distance = hamming(mine, from_signed64(cand.simhash))
            if distance <= cfg.simhash_max_distance and (best is None or distance < best[0]):
                best = (distance, cand.duplicate_of or cand.id)
        if best is not None:
            return DuplicateMatch("near", best[1], best[0])
    return None


async def find_article_duplicate(
    repos: Repos,
    article_id: uuid.UUID,
    fp: Fingerprint,
    now: datetime,
    cfg: DedupConfig,
    scene: str | None = None,
) -> DuplicateMatch | None:
    """Phase 2: the same checks among public-source articles (the same story on two sites, a
    feed that re-publishes an entry under a new link), for the same destination language
    (D-26). Channel posts and articles are compared by meaning only in Phase 3 (semantic
    dedup)."""
    since = now - timedelta(days=cfg.window_days)
    if fp.content_hash is not None:
        same = await repos.articles.exact_match(fp.content_hash, since, article_id, scene)
        if same is not None:
            return DuplicateMatch("exact", same.duplicate_of or same.id, 0)
    if cfg.near_enabled and fp.simhash is not None:
        mine = from_signed64(fp.simhash)
        best: tuple[int, uuid.UUID] | None = None
        candidates = await repos.articles.near_candidates(
            since, article_id, cfg.max_candidates, scene
        )
        for cand in candidates:
            distance = hamming(mine, from_signed64(cand.simhash))
            if distance <= cfg.simhash_max_distance and (best is None or distance < best[0]):
                best = (distance, cand.duplicate_of or cand.id)
        if best is not None:
            return DuplicateMatch("near", best[1], best[0])
    return None
