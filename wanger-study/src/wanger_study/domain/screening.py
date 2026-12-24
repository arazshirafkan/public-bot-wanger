"""What may go out without a human (Phase 1, no AI). Pure and explainable.

Three outcomes, strictest first:
- **reject** — advertising, promises of admission or visa, a scholarship that wants money first,
  round-ups, not study news, a country the bot does not cover, not an opportunity, unofficial costs;
- **hold** — only the owner may publish it: every visa or immigration item, everything from an
  unofficial source, and every deadline the source does not state clearly;
- **pass**.

An official institution is never "advertising": its warning about "guaranteed visa" offers is held
instead of dropped. The upfront-fee rule has no exception.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from wanger_study.config.models import INTERNATIONAL, AppConfig, CategoryConfig, SourceConfig, words
from wanger_study.core.keywords import KeywordMatcher
from wanger_study.core.text import normalize_for_match
from wanger_study.domain.classify import Classification, Texts
from wanger_study.domain.deadlines import DeadlineSet

SCHOLARSHIP = "scholarship"


class Verdict(StrEnum):
    PASS = "pass"  # noqa: S105 — a verdict, not a password
    HOLD = "hold"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class Screening:
    verdict: Verdict
    reasons: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "; ".join(self.reasons)


class Screener:
    def __init__(self, config: AppConfig) -> None:
        editorial = config.editorial
        self._categories = config.categories
        self._covered = {c.id for c in config.countries.active} | {INTERNATIONAL}
        self._immigration = KeywordMatcher(words(editorial.immigration_words))
        self._promo = KeywordMatcher(words(editorial.promo_phrases))
        self._fee = KeywordMatcher(words(editorial.upfront_fee_phrases))
        self._fee_exceptions = KeywordMatcher(words(editorial.upfront_fee_exceptions))
        self._roundup = KeywordMatcher(words(editorial.roundup_phrases))
        self._promo_tags = _normal_set(editorial.promo_tags)
        self._promo_urls = [p.lower() for p in editorial.promo_url_parts]

    def screen(
        self,
        texts: Texts,
        tags: list[str],
        url: str,
        source: SourceConfig,
        cls: Classification,
        deadlines: DeadlineSet,
    ) -> Screening:
        promo = self._promotion(texts, tags, url)
        if promo and not source.is_official:
            return Screening(Verdict.REJECT, promo)
        category = self._categories.get(cls.category)
        rejected = self._not_for_us(texts, tags, url, source, cls, category, deadlines)
        if rejected:
            return Screening(Verdict.REJECT, [rejected])
        assert category is not None
        reasons = [
            *promo,
            *self._sensitive(texts, source, category),
            *_deadline_doubts(category, deadlines),
        ]
        return Screening(Verdict.HOLD, reasons) if reasons else Screening(Verdict.PASS)

    def _promotion(self, texts: Texts, tags: list[str], url: str) -> list[str]:
        reasons = [f"promo_tag:{t}" for t in sorted(_normal_set(tags) & self._promo_tags)]
        reasons += [f"promo_url:{p}" for p in self._promo_urls if p in url.lower()]
        hits = [*self._promo.find(texts.title), *self._promo.find(texts.body)]
        return reasons + [f"promo:{h}" for h in dict.fromkeys(hits)]

    def _not_for_us(
        self,
        texts: Texts,
        tags: list[str],
        url: str,
        source: SourceConfig,
        cls: Classification,
        category: CategoryConfig | None,
        deadlines: DeadlineSet,
    ) -> str | None:
        for tag in sorted(_normal_set(tags) & _normal_set(source.exclude_tags)):
            return f"excluded_tag:{tag}"
        for part in source.exclude_url_parts:
            if part.lower() in url.lower():
                return f"excluded_url:{part}"
        for phrase in source.exclude_titles:
            if normalize_for_match(phrase) in texts.title:
                return f"excluded_title:{phrase}"
        roundup = self._roundup.find(texts.title)
        if roundup:
            return f"roundup:{roundup[0]}"
        if category is None:
            return "not_study_news"
        if not set(cls.countries) & self._covered:
            return "no_covered_country"
        if category.official_only and not source.is_official:
            return f"official_only:{category.id}"
        if (
            source.title_names
            and not category.owner_approval  # visa news is never dropped here
            and not KeywordMatcher(source.title_names).find(texts.title)
        ):
            return "headline_off_topic"
        if not cls.signal and not deadlines.items:
            return "not_an_opportunity" if category.opportunity else "no_news_signal"
        if SCHOLARSHIP in (category.id, *_mentioned(cls)):
            fee = self._upfront_fee(texts)
            if fee:
                return f"upfront_fee:{fee}"
        return None

    def _upfront_fee(self, texts: Texts) -> str | None:
        for place in (texts.title, texts.body):
            for exception in sorted(self._fee_exceptions.find(place), key=len, reverse=True):
                place = place.replace(exception, " ")
            hits = self._fee.find(place)
            if hits:
                return hits[0]
        return None

    def _sensitive(self, texts: Texts, source: SourceConfig, category: CategoryConfig) -> list[str]:
        reasons: list[str] = []
        if category.owner_approval:
            reasons.append(f"category:{category.id}")
        else:
            hits = [*self._immigration.find(texts.title), *self._immigration.find(texts.body)]
            if hits:
                reasons.append(f"immigration:{hits[0]}")
        if not source.is_official:
            reasons.append("unofficial_source")
        elif source.own_names and not KeywordMatcher(source.own_names).find(
            f"{texts.title}\n{texts.body}"
        ):
            reasons.append("maybe_not_its_own_call")
        return reasons


def _mentioned(cls: Classification) -> list[str]:
    return [key.split(":", 1)[1] for key in cls.matched if key.startswith("category:")]


def _deadline_doubts(category: CategoryConfig, deadlines: DeadlineSet) -> list[str]:
    reasons = [f"deadline_{d.status.value}:{d.raw[:60]}" for d in deadlines.unclear]
    if category.opportunity and deadlines.unassigned and not deadlines.items:
        reasons.append(f"date_without_role:{deadlines.unassigned[0]}")
    return reasons


def _normal_set(values: list[str]) -> frozenset[str]:
    return frozenset(normalize_for_match(v) for v in values)
