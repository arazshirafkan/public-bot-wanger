"""Turn a source post into destination text by mode (spec §5).

COPY uses no AI: the source text keeps its formatting (entities → HTML at publish time).
REWRITE / SUMMARIZE / SMART go through ``AIService``; an unavailable or failing AI, or a
post-check problem, sends the post to a human — never an incomplete text to the channel.

Phase 2 (all optional, Phase 1 callers unchanged): ``glossary`` (the channel's terms, D-23),
``source`` and ``cap`` (the source's reliability, D-20), ``precomputed`` (an AI classification
made earlier for the relevance filter — not asked twice), ``summary_only`` (a public-source
article: always a short summary of at most that many characters, written in Persian straight
from the source language — never a rewrite of the whole article, D-18), ``article_id`` (on the
``ai_runs`` rows). ``calls`` lists every successful call for the audit tables (D-24).
``language`` (D-26): the destination channel's — the AI writes in it (SMART translates a
source in another language into it first), the relevance question is about its rap scene, and
the post-check uses its translated-quote mark and its way of writing numbers.

``sensitive_check`` (D-25 for articles, D-54 for channel posts and their edits): the AI's look
for sensitive topics (golden rule 8) in a text the keyword lists may not cover.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from wanger_rapnews.ai.postcheck import postcheck
from wanger_rapnews.ai.provider import (
    AIBlocked,
    AIBudgetExhausted,
    AICall,
    AIFailed,
    AIUnavailable,
    ClassifyOutput,
)
from wanger_rapnews.ai.service import AIService, CallMeta
from wanger_rapnews.config.models import AIConfig, LanguagesConfig
from wanger_rapnews.enums import Mode, Verification
from wanger_rapnews.processing.classify import Classification
from wanger_rapnews.processing.verification import decide


@dataclass(frozen=True, slots=True)
class Transformed:
    mode_used: Mode
    headline: str | None = None
    #: plain AI text (None in COPY: the source text and its entities are published)
    text: str | None = None
    verification: Verification | None = None
    review_reasons: list[str] = field(default_factory=list)
    ai_output: dict[str, Any] | None = None
    scores: dict[str, int] | None = None
    #: Phase 2: every successful AI call (operation, answer) — for translations / summaries
    calls: list[CallMeta] = field(default_factory=list)
    #: Phase 2: the deterministic post-check's findings (empty = nothing found)
    postcheck: list[str] = field(default_factory=list)
    #: Phase 5 (D-42): the AI's categories (its classify answer); they can only make the
    #: review stricter, never let anything through
    categories: list[str] | None = None


#: why no AI text came back (``review_reasons``): the article pipeline waits or retries on the
#: first two instead of asking a human
AI_BUDGET = "ai_budget"
AI_FAILED = "ai_failed"
AI_UNAVAILABLE = "ai_unavailable"
AI_BLOCKED = "ai_blocked"
#: D-25 / D-54 (review reasons): the AI called the text sensitive / could not answer
SENSITIVE_AI = "sensitive_ai"
SENSITIVE_UNCHECKED = "sensitive_unchecked"


class _SkipAnalysis(Exception):
    """``analyse=False``: leave out the verify / classify calls."""


class Transformer:
    def __init__(
        self, ai: AIService, cfg: AIConfig, languages: LanguagesConfig | None = None
    ) -> None:
        self._ai = ai
        self._cfg = cfg
        self._languages = languages or LanguagesConfig()

    async def run(
        self,
        *,
        post_id: uuid.UUID | None,
        mode: Mode,
        text: str,
        classification: Classification,
        article_id: uuid.UUID | None = None,
        glossary: str = "",
        source: str = "",
        cap: Verification = Verification.REPORTED,
        precomputed: ClassifyOutput | None = None,
        summary_only: int | None = None,
        language: str = "fa",
        analyse: bool = True,
    ) -> Transformed:
        """``analyse=False`` (Phase 6, D-48): only the text — no verify / classify calls (a
        routed copy shows its news' own «📌» line, so their answers would not be used)."""
        if mode is Mode.COPY or not text.strip():
            return Transformed(mode_used=Mode.COPY)
        if not self._ai.available:
            return Transformed(mode_used=mode, review_reasons=[AI_UNAVAILABLE])
        source_text = text[: self._cfg.max_input_chars]
        provider = self._ai.provider
        steps: list[str] = []
        calls: list[CallMeta] = []

        async def ask[M: BaseModel](operation: str, call: Callable[[], Awaitable[AICall[M]]]) -> M:
            return await self._ai.run(operation, post_id, call, article_id=article_id, meta=calls)

        try:
            chosen = mode
            if summary_only is not None:
                chosen, source_for_ai = Mode.SUMMARIZE, source_text
            elif mode is Mode.SMART:
                if classification.language not in (None, language):
                    translated = await ask(
                        "translate",
                        lambda: provider.translate(source_text, language, glossary=glossary),
                    )
                    steps.append("translate")
                    source_for_ai = translated.text
                else:
                    source_for_ai = source_text
                chosen = (
                    Mode.SUMMARIZE
                    if len(source_for_ai) > self._cfg.smart_summary_chars
                    else Mode.REWRITE
                )
            else:
                source_for_ai = source_text
            if chosen is Mode.SUMMARIZE:
                limit = max(80, int(len(source_for_ai) * self._cfg.max_summary_ratio))
                if summary_only is not None:
                    limit = min(limit, summary_only)
                summary = await ask(
                    "summarize",
                    lambda: provider.summarize(
                        source_for_ai, max_chars=limit, glossary=glossary, language=language
                    ),
                )
                headline, body = summary.headline, summary.summary
                too_long = len(body) > limit
            else:
                rewrite = await ask(
                    "rewrite",
                    lambda: provider.rewrite(source_for_ai, glossary=glossary, language=language),
                )
                headline, body = rewrite.headline, rewrite.text
                too_long = False
            steps.append(chosen.value)
            verdict: Verification | None = None
            scores: dict[str, int] | None = None
            ai_categories: list[str] | None = None
            try:
                if not analyse:
                    raise _SkipAnalysis
                verdict = (
                    await ask("verify", lambda: provider.verify(source_text, source=source))
                ).verification
                scored = precomputed or await ask(
                    "classify", lambda: provider.classify(source_text, scene=language)
                )
                scores = {"importance": scored.importance, "confidence": scored.confidence}
                ai_categories = [c.value for c in scored.categories]
            except _SkipAnalysis:
                verdict, scores = None, None
            except AIBudgetExhausted:
                raise
            except AIFailed:
                verdict, scores = None, None  # no verdict → «تأییدنشده», no score gate
        except AIBudgetExhausted:
            return Transformed(mode_used=mode, review_reasons=[AI_BUDGET], calls=calls)
        except AIUnavailable:
            return Transformed(mode_used=mode, review_reasons=[AI_UNAVAILABLE], calls=calls)
        except AIBlocked:
            return Transformed(mode_used=mode, review_reasons=[AI_BLOCKED], calls=calls)
        except AIFailed:
            return Transformed(mode_used=mode, review_reasons=[AI_FAILED], calls=calls)
        check = postcheck(
            source_text,
            f"{headline}\n{body}",
            language=language,
            source_language=classification.language,
            quote_marks=(self._languages.pack(language).quote_mark,),
        )
        reasons = [f"postcheck:{p}" for p in check.problems]
        if too_long:
            reasons.append("summary_too_long")
        return Transformed(
            mode_used=Mode.SUMMARIZE if summary_only is not None else mode,
            headline=headline.strip(),
            text=body.strip(),
            verification=decide(classification, verdict, cap=cap),
            review_reasons=reasons,
            ai_output={
                "steps": steps,
                "headline": headline,
                "text": body,
                "translated_quotes": check.translated_quotes,
            },
            scores=scores,
            calls=calls,
            postcheck=list(check.problems),
            categories=ai_categories,
        )

    def needs_sensitive_check(self, language: str | None, text: str) -> bool:
        """D-54: a channel post (or an edit of one) the keyword lists may not cover —
        ``ai.sensitive_check``: not in Persian (the default), always, or never. A bot without
        an AI provider keeps the keyword lists alone (D-07), as before."""
        if not text.strip() or not self._ai.available:
            return False
        match self._cfg.sensitive_check:
            case "always":
                return True
            case "non_persian":
                return language != "fa"
            case _:
                return False

    async def sensitive_check(
        self, *, post_id: uuid.UUID | None, text: str
    ) -> tuple[list[str], dict[str, Any]]:
        """D-54 (as D-25): the review reasons and what was found. «Sensitive» → a human looks;
        «not sensitive» turns no rule off; not answered (AI off, out of budget, failed,
        blocked) → a human looks — never published unlooked-at (golden rule 8)."""
        why = await self._ai.usable()
        if why is not None:
            return [SENSITIVE_UNCHECKED], {"unchecked": why}
        provider = self._ai.provider
        source_text = text[: self._cfg.max_input_chars]
        try:
            found = await self._ai.run(
                "detect_sensitive_content",
                post_id,
                lambda: provider.detect_sensitive_content(source_text),
            )
        except AIBudgetExhausted:
            return [SENSITIVE_UNCHECKED], {"unchecked": "budget"}
        except AIUnavailable:
            return [SENSITIVE_UNCHECKED], {"unchecked": "unavailable"}
        except AIBlocked:
            return [SENSITIVE_UNCHECKED], {"unchecked": "blocked"}
        except AIFailed:
            return [SENSITIVE_UNCHECKED], {"unchecked": "failed"}
        info: dict[str, Any] = {
            "sensitive": found.sensitive,
            "topics": [str(t)[:40] for t in found.topics][:5],
            "reason": found.reason[:200],
        }
        return ([SENSITIVE_AI] if found.sensitive else []), info

    async def translate_text(
        self,
        *,
        post_id: uuid.UUID | None,
        text: str,
        source_language: str | None,
        language: str,
        article_id: uuid.UUID | None = None,
        glossary: str = "",
    ) -> Transformed:
        """D-53: a translation only (an admin's note under a translated copy) — no rewrite, no
        headline, no verdict; the same post-check and translated-quote mark as a news text."""
        if not text.strip():
            return Transformed(mode_used=Mode.COPY)
        if not self._ai.available:
            return Transformed(mode_used=Mode.SMART, review_reasons=[AI_UNAVAILABLE])
        source_text = text[: self._cfg.max_input_chars]
        provider = self._ai.provider
        calls: list[CallMeta] = []
        try:
            translated = await self._ai.run(
                "translate",
                post_id,
                lambda: provider.translate(source_text, language, glossary=glossary),
                article_id=article_id,
                meta=calls,
            )
        except AIBudgetExhausted:
            return Transformed(mode_used=Mode.SMART, review_reasons=[AI_BUDGET], calls=calls)
        except AIUnavailable:
            return Transformed(mode_used=Mode.SMART, review_reasons=[AI_UNAVAILABLE], calls=calls)
        except AIBlocked:
            return Transformed(mode_used=Mode.SMART, review_reasons=[AI_BLOCKED], calls=calls)
        except AIFailed:
            return Transformed(mode_used=Mode.SMART, review_reasons=[AI_FAILED], calls=calls)
        check = postcheck(
            source_text,
            translated.text,
            language=language,
            source_language=source_language,
            quote_marks=(self._languages.pack(language).quote_mark,),
        )
        return Transformed(
            mode_used=Mode.SMART,
            text=translated.text.strip(),
            review_reasons=[f"postcheck:{p}" for p in check.problems],
            ai_output={
                "steps": ["translate"],
                "text": translated.text,
                "translated_quotes": check.translated_quotes,
            },
            calls=calls,
            postcheck=list(check.problems),
        )
