"""Rule-based gaming classification (Phase 1, no AI). Pure, deterministic and explainable.

For every item: is it about gaming, which platforms / publishers / series, which event type, and
may it be published without a human? Every decision keeps the keywords that caused it.

Order of the decision (the first that applies wins):
1. ``filtered`` / forbidden — piracy, cheats, account sales: never published;
2. ``irrelevant`` — films, TV, phones, general tech;
3. ``filtered`` — guides, "best of" lists, shop deals, sponsored posts, columns, podcasts;
4. ``held`` — a sensitive event or an accusation: only a human may publish it;
5. ``publish``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_gaming.config.models import ClassificationConfig, GamingFile, KeywordSet, NamedItem
from wanger_gaming.domain.enums import Decision, EventType, SourceScope
from wanger_gaming.domain.keywords import KeywordMatcher
from wanger_gaming.domain.text import normalize_for_match, truncate

#: "The post X appeared first on Y." — WordPress adds it to every item: the site's own name is
#: not part of the news.
_WORDPRESS_FOOTER = re.compile(r"\bthe post\b.{0,400}?\bappeared first on\b.*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class GamingClassification:
    decision: Decision
    reason: str  # e.g. "offtopic", "forbidden", "guide", "sensitive:layoffs"
    event_type: EventType
    platforms: list[str]
    platform_names: list[str]  # shown in the post: only names in the source's title or tags
    publishers: list[str]
    franchises: list[str]
    hashtags: list[str]
    gaming_score: int = 0
    offtopic_score: int = 0
    matched: dict[str, list[str]] = field(default_factory=dict)

    def explain(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "platform_names": self.platform_names,
            "hashtags": self.hashtags,
            "scores": {"gaming": self.gaming_score, "offtopic": self.offtopic_score},
            "matched": self.matched,
        }


@dataclass(frozen=True, slots=True)
class _Texts:
    title: str
    lead: str
    tags: str


@dataclass(frozen=True, slots=True)
class _Noise:
    id: str
    everywhere: bool
    except_events: frozenset[EventType]
    words: KeywordMatcher
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class _Event:
    type: EventType
    sensitive: bool
    lead: bool
    words: KeywordMatcher


class _Rules:
    """The matchers of one language (its own keywords and the English ones)."""

    def __init__(self, gaming: GamingFile, language: str) -> None:
        def words(keywords: KeywordSet) -> KeywordMatcher:
            return KeywordMatcher(keywords.for_language(language))

        self.game_terms = words(gaming.game_terms)
        self.offtopic = words(gaming.offtopic)
        self.offtopic_always = words(gaming.offtopic_always)
        self.accusations = words(gaming.accusations)
        self.platforms = [(p, words(p.keywords)) for p in gaming.platforms]
        self.events = [_Event(e.id, e.sensitive, e.lead, words(e.keywords)) for e in gaming.events]
        self.noise = [
            _Noise(
                n.id,
                n.everywhere,
                frozenset(n.except_events),
                words(n.keywords),
                tuple(re.compile(p) for p in n.patterns),
            )
            for n in gaming.noise
        ]


class GamingClassifier:
    def __init__(self, gaming: GamingFile, cfg: ClassificationConfig) -> None:
        self._gaming = gaming
        self._cfg = cfg
        self._rules = {lang: _Rules(gaming, lang) for lang in gaming.languages}
        self._models = {
            p.id: [(m.name, KeywordMatcher(m.keywords)) for m in p.models] for p in gaming.platforms
        }
        self._publishers = [(p, KeywordMatcher([p.name, *p.keywords])) for p in gaming.publishers]
        self._franchises = [(f, KeywordMatcher(f.keywords)) for f in gaming.franchises]

    # ---------------------------------------------------------------- scoring helpers
    def _score(self, matcher: KeywordMatcher, texts: _Texts) -> tuple[int, list[str]]:
        cfg = self._cfg
        title, tags, lead = (matcher.find(t) for t in (texts.title, texts.tags, texts.lead))
        score = (
            cfg.title_weight * len(title) + cfg.tag_weight * len(tags) + cfg.body_weight * len(lead)
        )
        return score, list(dict.fromkeys(title + tags + lead))

    def _named(
        self, items: list[tuple[NamedItem, KeywordMatcher]], texts: _Texts
    ) -> tuple[list[NamedItem], int, list[str]]:
        """The items found, the ones in the title first (in the order of the title)."""
        found: list[tuple[int, int, NamedItem]] = []
        total = 0
        words: list[str] = []
        for index, (item, matcher) in enumerate(items):
            score, hits = self._score(matcher, texts)
            if not score:
                continue
            total += score
            words += hits
            position = min((texts.title.find(h) for h in hits if h in texts.title), default=10_000)
            found.append((position, index, item))
        return [item for _pos, _index, item in sorted(found, key=lambda f: f[:2])], total, words

    # ---------------------------------------------------------------- the decision
    def classify(
        self,
        title: str,
        body: str,
        tags: Sequence[str] = (),
        *,
        language: str = "en",
        scope: SourceScope = SourceScope.MIXED,
    ) -> GamingClassification:
        rules = self._rules.get(language)
        if rules is None:  # config validation prevents it; never publish what we cannot read
            return GamingClassification(
                Decision.HELD, "unsupported_language", EventType.OTHER, [], [], [], [], []
            )
        lead = truncate(_WORDPRESS_FOOTER.sub("", " ".join(body.split())), self._cfg.lead_chars)
        texts = _Texts(
            normalize_for_match(title),
            normalize_for_match(lead),
            normalize_for_match(" ; ".join(tags)),
        )
        matched: dict[str, list[str]] = {}

        platforms: list[str] = []
        platform_names: list[str] = []
        gaming_score = 0
        for platform, matcher in rules.platforms:
            score, hits = self._score(matcher, texts)
            in_source_label = bool(matcher.find(texts.title) or matcher.find(texts.tags))
            models: list[str] = []
            for name, model_matcher in self._models[platform.id]:
                model_score, model_hits = self._score(model_matcher, texts)
                score += model_score
                hits += model_hits
                if model_matcher.find(texts.title) or model_matcher.find(texts.tags):
                    models.append(name)
            if score:
                gaming_score += score
                platforms.append(platform.id)
                matched[f"platform:{platform.id}"] = list(dict.fromkeys(hits))
                if models:
                    platform_names += models
                elif in_source_label:
                    platform_names.append(platform.name)
        publishers, score, hits = self._named(self._publishers, texts)
        gaming_score += score
        if hits:
            matched["publishers"] = hits
        franchises, score, hits = self._named(self._franchises, texts)
        gaming_score += score
        if hits:
            matched["franchises"] = hits
        score, hits = self._score(rules.game_terms, texts)
        gaming_score += score
        if hits:
            matched["game_terms"] = hits

        offtopic_score, hits = self._score(rules.offtopic, texts)
        if hits:
            matched["offtopic"] = hits

        event, sensitive = self._events(rules, texts, matched)
        decision, reason = self._decide(
            rules, texts, scope, gaming_score, offtopic_score, event, sensitive, matched
        )
        return GamingClassification(
            decision=decision,
            reason=reason,
            event_type=event,
            platforms=platforms,
            platform_names=platform_names,
            publishers=[p.id for p in publishers],
            franchises=[f.id for f in franchises],
            hashtags=self._hashtags(franchises, platforms, texts, rules),
            gaming_score=gaming_score,
            offtopic_score=offtopic_score,
            matched=matched,
        )

    def _events(
        self, rules: _Rules, texts: _Texts, matched: dict[str, list[str]]
    ) -> tuple[EventType, str | None]:
        """The event type, and the sensitive reason if ANY sensitive event is mentioned."""
        in_title: list[_Event] = []
        in_lead: list[_Event] = []
        for event in rules.events:
            title_hits = event.words.find(texts.title)
            lead_hits = event.words.find(texts.lead) if event.lead else []
            if title_hits:
                in_title.append(event)
            elif lead_hits:
                in_lead.append(event)
            if title_hits or lead_hits:
                matched[f"event:{event.type.value}"] = list(dict.fromkeys(title_hits + lead_hits))
        sensitive = next((e for e in in_title + in_lead if e.sensitive), None)
        first = next(iter(in_title + in_lead), None)
        return (
            first.type if first else EventType.OTHER,
            f"sensitive:{sensitive.type.value}" if sensitive else None,
        )

    def _decide(
        self,
        rules: _Rules,
        texts: _Texts,
        scope: SourceScope,
        gaming: int,
        offtopic: int,
        event: EventType,
        sensitive: str | None,
        matched: dict[str, list[str]],
    ) -> tuple[Decision, str]:
        noise = self._noise(rules, texts, event, matched)
        if noise is not None and noise.everywhere:
            return Decision.FILTERED, noise.id
        if about_a_film := rules.offtopic_always.find(texts.title):
            matched["offtopic_always"] = about_a_film
            return Decision.IRRELEVANT, "offtopic_title"
        if rules.offtopic.find(texts.title):
            # the title is about a film, a phone …: only a game word OUTSIDE those phrases saves it
            if not rules.game_terms.find(rules.offtopic.remove(texts.title)):
                return Decision.IRRELEVANT, "offtopic_title"
        elif scope is SourceScope.GAMING and offtopic > gaming:
            return Decision.IRRELEVANT, "offtopic"
        if scope is SourceScope.MIXED:
            if gaming < self._cfg.min_gaming_score:
                return Decision.IRRELEVANT, "not_gaming"
            if offtopic >= gaming:
                return Decision.IRRELEVANT, "offtopic"
        if noise is not None:
            return Decision.FILTERED, noise.id
        if sensitive is not None:
            return Decision.HELD, sensitive
        accusation = rules.accusations.find(texts.title) + rules.accusations.find(texts.lead)
        if accusation:
            matched["accusations"] = list(dict.fromkeys(accusation))
            return Decision.HELD, "sensitive:accusation"
        return Decision.PUBLISH, "ok"

    def _noise(
        self, rules: _Rules, texts: _Texts, event: EventType, matched: dict[str, list[str]]
    ) -> _Noise | None:
        for noise in rules.noise:
            if event in noise.except_events:
                continue
            hits = noise.words.find(texts.title) + noise.words.find(texts.tags)
            hits += [m.group(0) for p in noise.patterns if (m := p.search(texts.title))]
            if noise.everywhere:
                hits += noise.words.find(texts.lead)
            if hits:
                matched[f"noise:{noise.id}"] = list(dict.fromkeys(hits))
                return noise
        return None

    # ---------------------------------------------------------------- hashtags
    def _hashtags(
        self, franchises: list[NamedItem], platforms: list[str], texts: _Texts, rules: _Rules
    ) -> list[str]:
        """The series in the title, then platforms the title or the tags name; at most 3."""
        limit = self._cfg.max_hashtags
        by_id = dict(self._franchises_by_id())
        tags = [
            f.hashtag
            for f in franchises
            if f.hashtag and (by_id[f.id].find(texts.title) or by_id[f.id].find(texts.tags))
        ][:1]
        for platform, matcher in rules.platforms:
            named = matcher.find(texts.title) or matcher.find(texts.tags)
            named = named or [
                name
                for name, m in self._models[platform.id]
                if m.find(texts.title) or m.find(texts.tags)
            ]
            if platform.id in platforms and named and platform.hashtag:
                tags.append(platform.hashtag)
        return list(dict.fromkeys(tags or [self._gaming.generic_hashtag]))[:limit]

    def _franchises_by_id(self) -> list[tuple[str, KeywordMatcher]]:
        return [(f.id, matcher) for f, matcher in self._franchises]
