"""The Persian-rap relevance filter for public sources (spec §2, §11; docs/DECISIONS.md D-19).

Pure and explainable. Three kinds of words (``classification.yaml``):

- **topic** (``relevance``): rap / hip-hop words — «رپ», "rapper", «دیس‌ترک» …
- **context** (``persian_context``): Iran / Persian words — «ایران», "Persian", "Tehran" …;
  a text written in Persian is a Persian context by itself
- **artists**: stage names the channel follows — a name is topic AND context

A ``dedicated`` source (only Persian rap) skips the filter. Otherwise: no topic and no context
→ left out without asking any AI (cost order, spec §9). Anything else is decided by the AI's
classification (``is_rap_news`` with enough confidence); without an AI, topic + context is
enough and the rest follows ``relevance.unsure_without_ai``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from wanger_rapnews.config.models import ClassificationConfig, RelevanceConfig
from wanger_rapnews.enums import SourceScope
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.normalize import tokens

Verdict = Literal["relevant", "irrelevant", "review"]


@dataclass(frozen=True, slots=True)
class Signals:
    topic: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    persian_text: bool = False

    @property
    def has_topic(self) -> bool:
        return bool(self.topic or self.artists)

    @property
    def has_context(self) -> bool:
        return bool(self.context or self.artists or self.persian_text)

    def as_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "context": self.context,
            "artists": self.artists,
            "persian_text": self.persian_text,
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
    def __init__(self, classification: ClassificationConfig, cfg: RelevanceConfig) -> None:
        self._topic = KeywordSet.of(classification.relevance)
        self._context = KeywordSet.of(classification.persian_context)
        self._artists = KeywordSet.of(classification.artists)
        self._cfg = cfg

    def signals(self, text: str, language: str | None) -> Signals:
        forms = [tokens(text, zwnj=""), tokens(text, zwnj=" ")]
        return Signals(
            topic=self._topic.found(forms),
            context=self._context.found(forms),
            artists=self._artists.found(forms),
            persian_text=language == "fa",
        )

    def rules(self, text: str, language: str | None, scope: SourceScope | str) -> RuleResult:
        signals = self.signals(text, language)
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
