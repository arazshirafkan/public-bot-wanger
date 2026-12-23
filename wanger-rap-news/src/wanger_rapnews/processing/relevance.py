"""The relevance filter for public sources (spec §2, §11; docs/DECISIONS.md D-19, D-26): is
this item about the rap scene of its channel — Persian rap for the Persian channel, Russian rap
for the Russian one?

Pure and explainable. Three kinds of words:

- **topic** (``classification.yaml`` ``relevance``, every language): «رپ», "rapper", «рэп» …
- **context** (``languages.yaml``, per scene): «ایران», "Persian" … for ``fa``; «Россия»,
  "Moscow" … for ``ru``; a text written in the scene's language is a context by itself
- **artists** (``languages.yaml``, per scene): a stage name is topic AND context

A ``dedicated`` source (only that scene's rap) skips the filter. Otherwise: no topic and no
context → left out without asking any AI (cost order, spec §9). Anything else is decided by the
AI's classification (``is_rap_news`` for that scene, with enough confidence); without an AI,
topic + context is enough and the rest follows ``relevance.unsure_without_ai``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from wanger_rapnews.config.models import ClassificationConfig, LanguagesConfig, RelevanceConfig
from wanger_rapnews.enums import SourceScope
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.normalize import tokens

Verdict = Literal["relevant", "irrelevant", "review"]


@dataclass(frozen=True, slots=True)
class Signals:
    topic: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    #: the text is written in the scene's language (a Persian text for the Persian channel)
    scene_text: bool = False
    scene: str = "fa"

    @property
    def has_topic(self) -> bool:
        return bool(self.topic or self.artists)

    @property
    def has_context(self) -> bool:
        return bool(self.context or self.artists or self.scene_text)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scene": self.scene,
            "topic": self.topic,
            "context": self.context,
            "artists": self.artists,
            "scene_text": self.scene_text,
        }


@dataclass(frozen=True, slots=True)
class RuleResult:
    """``final``: decided by the rules alone; otherwise the AI (or the no-AI rule) decides."""

    verdict: Verdict
    reason: str
    signals: Signals
    final: bool

    def as_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "reason": self.reason, **self.signals.as_dict()}


class RelevanceFilter:
    def __init__(
        self,
        classification: ClassificationConfig,
        cfg: RelevanceConfig,
        languages: LanguagesConfig | None = None,
    ) -> None:
        self._languages = languages or LanguagesConfig()
        self._topic = KeywordSet.of(classification.relevance)
        self._context = {
            code: KeywordSet.of(pack.context) for code, pack in self._languages.languages.items()
        }
        self._artists = {
            code: KeywordSet.of(pack.artists) for code, pack in self._languages.languages.items()
        }
        self._cfg = cfg

    def signals(self, text: str, language: str | None, scene: str | None = None) -> Signals:
        code = self._languages.code(scene)
        forms = [tokens(text, zwnj=""), tokens(text, zwnj=" ")]
        return Signals(
            topic=self._topic.found(forms),
            context=self._context[code].found(forms),
            artists=self._artists[code].found(forms),
            scene_text=language == code,
            scene=code,
        )

    def rules(
        self,
        text: str,
        language: str | None,
        scope: SourceScope | str,
        scene: str | None = None,
    ) -> RuleResult:
        """``scene``: the channel's language (D-26; None → the default language)."""
        signals = self.signals(text, language, scene)
        if SourceScope(scope) is SourceScope.DEDICATED:
            return RuleResult("relevant", "dedicated_source", signals, final=True)
        if not signals.has_topic and not signals.has_context:
            return RuleResult("irrelevant", "no_signal", signals, final=True)
        if signals.has_topic and signals.has_context:
            return RuleResult("relevant", "topic_and_context", signals, final=False)
        reason = "topic_only" if signals.has_topic else "context_only"
        return RuleResult("irrelevant", reason, signals, final=False)

    def without_ai(self, result: RuleResult) -> RuleResult:
        """No AI to ask: topic + context is enough; the rest is left out or goes to a human."""
        if result.final or result.reason == "topic_and_context":
            return RuleResult(result.verdict, result.reason, result.signals, final=True)
        verdict: Verdict = "review" if self._cfg.unsure_without_ai == "review" else "irrelevant"
        return RuleResult(verdict, f"{result.reason}_no_ai", result.signals, final=True)

    def with_ai(self, result: RuleResult, is_rap_news: bool, confidence: int) -> RuleResult:
        if result.final:
            return result
        if is_rap_news and confidence >= self._cfg.ai_min_confidence:
            return RuleResult("relevant", f"ai_yes_{confidence}", result.signals, final=True)
        why = "ai_no" if not is_rap_news else f"ai_unsure_{confidence}"
        return RuleResult("irrelevant", why, result.signals, final=True)
