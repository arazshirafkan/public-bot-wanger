"""DEDUPLICATE stage, levels 1 and 2 (no AI). Level 3 (same event) is Phase 3's EventMatcher.

Every duplicate points at the ROOT original (``duplicate_of_id``), so chains never form.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from rapidfuzz import fuzz, process

from wanger_study.config.models import DedupConfig
from wanger_study.core.fingerprint import from_signed64, hamming
from wanger_study.core.text import tokens
from wanger_study.db.repositories import NearCandidate, Repositories
from wanger_study.db.tables import Article
from wanger_study.domain.article import ArticleDraft
from wanger_study.domain.duplicates import (
    EXACT_TEXT_MIN_TOKENS,
    replaced_words,
    same_opportunity,
    same_text,
    same_title,
    undated,
)
from wanger_study.domain.enums import DedupLevel

#: how many title look-alikes to confirm (numbers check) after the rapidfuzz search
TITLE_SHORTLIST = 20


@dataclass(frozen=True, slots=True)
class DedupHit:
    original_id: int
    level: DedupLevel
    kind: str  # url | content | text | title
    score: float | None = None
    deadline_key: str = ""  # what the matched item said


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
                article.effective_at,
                article.deadline_key,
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
        window = timedelta(hours=cfg.window_hours)
        around = draft.effective_time
        exact = await repos.articles.exact_match(
            draft.url_key,
            draft.content_hash,
            EXACT_TEXT_MIN_TOKENS,
            draft.token_count,
            around,
            window,
        )
        if exact is not None:
            article, kind = exact
            return DedupHit(
                article.duplicate_of_id or article.id,
                DedupLevel.EXACT,
                kind,
                deadline_key=article.deadline_key,
            )
        # level 2a: text (SimHash prefilter → Jaccard confirmation)
        if draft.simhash is not None and draft.token_count >= cfg.near_duplicate_min_tokens:
            words = draft_words(draft)
            for cand, _distance in self.index.by_simhash(
                draft.simhash, cfg.near_duplicate_max_hamming, cfg.near_duplicate_min_tokens
            ):
                if abs(cand.effective_at - around) > window:
                    continue  # the same wording at another time is another event
                other = await repos.articles.get(cand.article_id)
                if other is None or replaced_words(draft.title_key.split(), cand.title_key.split()):
                    continue
                score = same_text(words, article_words(other), cfg)
                if score is not None:
                    return DedupHit(
                        cand.original_id,
                        DedupLevel.NEAR,
                        "text",
                        round(score, 3),
                        cand.deadline_key,
                    )
        # level 2b: title (rapidfuzz), same numbers required
        for cand in self.index.by_title(draft.title_key, cfg.title_min_ratio):
            if abs(cand.effective_at - around) > window:
                continue
            score = same_title(draft.title_key, cand.title_key, cfg)
            if score is not None:
                return DedupHit(
                    cand.original_id,
                    DedupLevel.NEAR,
                    "title",
                    round(score, 1),
                    cand.deadline_key,
                )
        return None

    def other_deadline(self, draft: ArticleDraft, deadline_key: str) -> int | None:
        """An earlier item with the same headline, dates aside, but with another deadline."""
        if not deadline_key:
            return None
        name = undated(draft.title_key)
        for cand in reversed(self.index.items):
            if (
                cand.deadline_key
                and cand.deadline_key != deadline_key
                and same_opportunity(name, undated(cand.title_key), self._cfg)
            ):
                return cand.original_id
        return None
