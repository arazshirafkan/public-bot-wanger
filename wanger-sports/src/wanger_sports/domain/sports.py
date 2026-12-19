"""Rule-based sport classification (Phase 1, no AI): sport, competition and hashtags.

Deterministic and explainable: every decision keeps the keywords that caused it. A
competition keyword ("Premier League") also counts for its sport. A single-sport source keeps
its sport unless another sport clearly wins (``source_default_margin``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_sports.config.models import ClassificationConfig, SportsFile
from wanger_sports.domain.keywords import KeywordMatcher
from wanger_sports.domain.text import normalize_for_match


@dataclass(frozen=True, slots=True)
class SportClassification:
    sport: str
    competition: str | None
    hashtags: list[str]
    reason: str  # keywords | source_default | source_default_kept | unknown
    scores: dict[str, int] = field(default_factory=dict)
    matched: dict[str, list[str]] = field(default_factory=dict)

    def explain(self) -> dict[str, Any]:
        return {
            "sport": self.sport,
            "competition": self.competition,
            "reason": self.reason,
            "scores": self.scores,
            "matched": self.matched,
        }


@dataclass(frozen=True, slots=True)
class _Texts:
    title: str
    body: str
    tags: str


class SportClassifier:
    def __init__(self, sports: SportsFile, cfg: ClassificationConfig) -> None:
        self._sports = sports
        self._cfg = cfg
        active = [s for s in sports.sports if s.active]
        self._sport_matchers = [(s.id, KeywordMatcher(s.keywords.all())) for s in active]
        self._competition_matchers = [
            (s.id, c.id, KeywordMatcher([c.name_en, c.name_fa, *c.keywords.all()]))
            for s in active
            for c in s.competitions
        ]

    def _score(self, matcher: KeywordMatcher, texts: _Texts) -> tuple[int, list[str]]:
        cfg = self._cfg
        in_title = matcher.find(texts.title)
        in_body = matcher.find(texts.body)
        in_tags = matcher.find(texts.tags)
        score = (
            cfg.title_weight * len(in_title)
            + cfg.body_weight * len(in_body)
            + cfg.tag_weight * len(in_tags)
        )
        return score, list(dict.fromkeys(in_title + in_tags + in_body))

    def classify(
        self,
        title: str,
        body: str,
        tags: Sequence[str] = (),
        *,
        default_sport: str | None = None,
        default_competition: str | None = None,
    ) -> SportClassification:
        cfg = self._cfg
        texts = _Texts(
            normalize_for_match(title),
            normalize_for_match(body),
            normalize_for_match(" ; ".join(tags)),
        )
        matched: dict[str, list[str]] = {}
        scores: dict[str, int] = {}
        for sport_id, matcher in self._sport_matchers:
            score, hits = self._score(matcher, texts)
            if score:
                scores[sport_id] = score
                matched[f"sport:{sport_id}"] = hits
        competition_scores: dict[str, tuple[str, int]] = {}
        for sport_id, comp_id, matcher in self._competition_matchers:
            score, hits = self._score(matcher, texts)
            if score:
                competition_scores[comp_id] = (sport_id, score)
                matched[f"competition:{comp_id}"] = hits
                scores[sport_id] = scores.get(sport_id, 0) + score

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        sport, reason = cfg.unknown_sport, "unknown"
        if default_sport is not None and self._sports.get(default_sport) is not None:
            sport, reason = default_sport, "source_default"
            if ranked and ranked[0][0] != default_sport:
                own = scores.get(default_sport, 0)
                if ranked[0][1] >= own + cfg.source_default_margin:
                    sport, reason = ranked[0][0], "keywords"
                else:
                    reason = "source_default_kept"
        elif ranked and ranked[0][1] >= cfg.min_sport_score:
            sport, reason = ranked[0][0], "keywords"

        competition = None
        candidates = sorted(
            (
                (score, comp_id)
                for comp_id, (sport_id, score) in competition_scores.items()
                if sport_id == sport and score >= cfg.min_competition_score
            ),
            key=lambda item: (-item[0], item[1]),
        )
        if candidates:
            competition = candidates[0][1]
        elif default_competition is not None and sport == default_sport:
            competition = default_competition

        return SportClassification(
            sport=sport,
            competition=competition,
            hashtags=self.hashtags(sport, competition),
            reason=reason,
            scores=dict(ranked),
            matched=matched,
        )

    def hashtags(self, sport_id: str, competition_id: str | None) -> list[str]:
        """Sport first, then competition; the generic tag for an unknown sport. At most 3."""
        limit = self._cfg.max_hashtags
        tags: list[str] = []
        sport = self._sports.get(sport_id)
        if sport is not None and sport_id != self._cfg.unknown_sport:
            tags.append(sport.hashtag)
        else:
            tags.append(self._cfg.generic_hashtag)
        comp = self._sports.competition(competition_id)
        if comp is not None and comp.hashtag not in tags:
            tags.append(comp.hashtag)
        return tags[:limit]
