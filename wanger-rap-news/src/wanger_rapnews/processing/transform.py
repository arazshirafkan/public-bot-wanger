"""Turn a source post into destination text by mode (spec §5).

COPY uses no AI: the source text keeps its formatting (entities → HTML at publish time).
REWRITE / SUMMARIZE / SMART go through ``AIService``; an unavailable or failing AI, or a
post-check problem, sends the post to a human — never an incomplete text to the channel.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from wanger_rapnews.ai.postcheck import postcheck
from wanger_rapnews.ai.provider import AIFailed, AIUnavailable
from wanger_rapnews.ai.service import AIService
from wanger_rapnews.config.models import AIConfig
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


class Transformer:
    def __init__(self, ai: AIService, cfg: AIConfig) -> None:
        self._ai = ai
        self._cfg = cfg

    async def run(
        self, *, post_id: uuid.UUID | None, mode: Mode, text: str, classification: Classification
    ) -> Transformed:
        if mode is Mode.COPY or not text.strip():
            return Transformed(mode_used=Mode.COPY)
        if not self._ai.available:
            return Transformed(mode_used=mode, review_reasons=["ai_unavailable"])
        source = text[: self._cfg.max_input_chars]
        provider = self._ai.provider
        steps: list[str] = []
        try:
            chosen = mode
            if mode is Mode.SMART:
                if classification.language not in (None, "fa"):
                    translated = await self._ai.run(
                        "translate", post_id, lambda: provider.translate(source, "fa")
                    )
                    steps.append("translate")
                    source_for_ai = translated.text
                else:
                    source_for_ai = source
                chosen = (
                    Mode.SUMMARIZE
                    if len(source_for_ai) > self._cfg.smart_summary_chars
                    else Mode.REWRITE
                )
            else:
                source_for_ai = source
            if chosen is Mode.SUMMARIZE:
                limit = max(80, int(len(source_for_ai) * self._cfg.max_summary_ratio))
                summary = await self._ai.run(
                    "summarize", post_id, lambda: provider.summarize(source_for_ai, max_chars=limit)
                )
                headline, body = summary.headline, summary.summary
                too_long = len(body) > limit
            else:
                rewrite = await self._ai.run(
                    "rewrite", post_id, lambda: provider.rewrite(source_for_ai)
                )
                headline, body = rewrite.headline, rewrite.text
                too_long = False
            steps.append(chosen.value)
            verdict: Verification | None = None
            scores: dict[str, int] | None = None
            try:
                verdict = (
                    await self._ai.run("verify", post_id, lambda: provider.verify(source))
                ).verification
                scored = await self._ai.run("classify", post_id, lambda: provider.classify(source))
                scores = {"importance": scored.importance, "confidence": scored.confidence}
            except AIFailed:
                verdict, scores = None, None  # no verdict → «تأییدنشده», no score gate
        except AIUnavailable:
            return Transformed(mode_used=mode, review_reasons=["ai_unavailable"])
        except AIFailed:
            return Transformed(mode_used=mode, review_reasons=["ai_failed"])
        check = postcheck(source, f"{headline}\n{body}")
        reasons = [f"postcheck:{p}" for p in check.problems]
        if too_long:
            reasons.append("summary_too_long")
        return Transformed(
            mode_used=mode,
            headline=headline.strip(),
            text=body.strip(),
            verification=decide(classification, verdict),
            review_reasons=reasons,
            ai_output={
                "steps": steps,
                "headline": headline,
                "text": body,
                "translated_quotes": check.translated_quotes,
            },
            scores=scores,
        )
