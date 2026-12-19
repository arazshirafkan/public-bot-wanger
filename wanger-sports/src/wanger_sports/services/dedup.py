"""DEDUPLICATE stage, levels 1 and 2 (no AI). Level 3 (same event) is Phase 3's EventMatcher.

Every duplicate points at the ROOT original (``duplicate_of_id``), so chains never form.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from rapidfuzz import fuzz, process

from wanger_sports.config.models import DedupConfig
from wanger_sports.db.repositories import NearCandidate, Repositories
from wanger_sports.db.tables import Article
from wanger_sports.domain.article import ArticleDraft
from wanger_sports.domain.duplicates import EXACT_TEXT_MIN_TOKENS, same_text, same_title
from wanger_sports.domain.enums import DedupLevel
from wanger_sports.domain.fingerprint import from_signed64, hamming
from wanger_sports.domain.text import tokens

#: how many title look-alikes to confirm (numbers check) after the rapidfuzz search
TITLE_SHORTLIST = 5


@dataclass(frozen=True, slots=True)
class DedupHit:
    original_id: int
    level: DedupLevel
    kind: str  # url | content | text | title
    score: float | None = None


def article_words(article: Article) -> set[str]:
    body = article.description_original or article.content_original
    return set(tokens(f"{article.title_original}\n{body}"))


def draft_words(draft: ArticleDraft) -> set[str]:
    return set(tokens(f"{draft.title_original}\n{draft.body_text}"))


class NearIndex:
    """Recent items kept in memory for one run (loaded once, extended on every insert)."""

    def __init__(self, candidates: list[NearCandidate]) -> None:
        self.items = list(candidates)
        self.titles = [c.title_key for c in self.items]

    def add(self, article: Article) -> None:
        self.items.append(
            NearCandidate(
                article.id,
                article.simhash,
                article.token_count,
                article.title_key,
                article.duplicate_of_id or article.id,
            )
        )
        self.titles.append(article.title_key)

    def by_simhash(
        self, simhash: int, max_distance: int, min_tokens: int
    ) -> list[tuple[NearCandidate, int]]:
        value = from_signed64(simhash)
        found = [
            (cand, distance)
            for cand in self.items
            if cand.simhash is not None
            and cand.token_count >= min_tokens
            and (distance := hamming(value, from_signed64(cand.simhash))) <= max_distance
        ]
        return sorted(found, key=lambda item: item[1])

    def by_title(self, title_key: str, cutoff: float) -> list[NearCandidate]:
        if not title_key or not self.titles:
            return []
        hits = process.extract(
            title_key,
            self.titles,
            scorer=fuzz.ratio,
            score_cutoff=cutoff,
            limit=TITLE_SHORTLIST,
        )
        return [self.items[index] for _choice, _score, index in hits]


class DedupService:
    def __init__(self, cfg: DedupConfig) -> None:
        self._cfg = cfg
        self.index = NearIndex([])

    async def prepare(self, repos: Repositories, now: datetime) -> None:
        since = now - timedelta(hours=self._cfg.window_hours)
        self.index = NearIndex(
            await repos.articles.near_candidates(since, self._cfg.max_candidates)
        )

    async def check(self, repos: Repositories, draft: ArticleDraft) -> DedupHit | None:
        """Is this draft a copy of anything already stored (any status)?"""
        cfg = self._cfg
        exact = await repos.articles.exact_match(
            draft.url_key, draft.content_hash, EXACT_TEXT_MIN_TOKENS, draft.token_count
        )
        if exact is not None:
            article, kind = exact
            return DedupHit(article.duplicate_of_id or article.id, DedupLevel.EXACT, kind)
        # level 2a: text (SimHash prefilter → Jaccard confirmation)
        if draft.simhash is not None and draft.token_count >= cfg.near_duplicate_min_tokens:
            words = draft_words(draft)
            for cand, _distance in self.index.by_simhash(
                draft.simhash, cfg.near_duplicate_max_hamming, cfg.near_duplicate_min_tokens
            ):
                other = await repos.articles.get(cand.article_id)
                if other is None:
                    continue
                score = same_text(words, article_words(other), cfg)
                if score is not None:
                    return DedupHit(cand.original_id, DedupLevel.NEAR, "text", round(score, 3))
        # level 2b: title (rapidfuzz), same numbers required
        for cand in self.index.by_title(draft.title_key, cfg.title_min_ratio):
            score = same_title(draft.title_key, cand.title_key, cfg)
            if score is not None:
                return DedupHit(cand.original_id, DedupLevel.NEAR, "title", round(score, 1))
        return None
