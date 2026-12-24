"""``FakeAIProvider``: deterministic, offline, for tests only (spec §5; tests never call a real AI
API). The runtime never selects it — tests inject it. ``outputs`` replaces an answer (a model,
or a function of the input text) to simulate a hallucination; ``errors`` makes a call fail."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel

from wanger_rapnews.ai.prompts import PromptBook, PromptError
from wanger_rapnews.ai.provider import (
    AICall,
    ClassifyOutput,
    DuplicateOutput,
    EmbedOutput,
    EntitiesOutput,
    FactsOutput,
    HeadlineOutput,
    RewriteOutput,
    SensitiveOutput,
    SummaryOutput,
    TranslateOutput,
    VerifyOutput,
)
from wanger_rapnews.enums import Category, Verification
from wanger_rapnews.processing.language import detect_language

M = TypeVar("M", bound=BaseModel)


def _first_words(text: str, count: int) -> str:
    return " ".join(text.split()[:count]) or "خبر"


class FakeAIProvider:
    name = "fake"

    def __init__(
        self,
        prompts: PromptBook | None = None,
        *,
        outputs: dict[str, BaseModel | Callable[[str], BaseModel]] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self._prompts = prompts
        self.outputs = dict(outputs or {})
        self.errors = dict(errors or {})
        self.calls: list[tuple[str, str]] = []
        #: Phase 2: the keyword arguments of each call (glossary, source …), in call order
        self.kwargs: list[tuple[str, dict[str, Any]]] = []
        #: Phase 3: text fragment → the embedding of every text that contains it
        self.vectors: dict[str, list[float]] = {}

    def _version(self, name: str) -> str:
        if self._prompts is not None:
            try:
                return self._prompts.get(name).version
            except PromptError:
                pass
        return f"{name}.v1+fake"

    def _answer(self, name: str, text: str, default: M) -> AICall[M]:
        self.calls.append((name, text))
        if name in self.errors:
            raise self.errors[name]
        override: Any = self.outputs.get(name)
        output = override(text) if callable(override) else override
        return AICall(
            output=output if output is not None else default,
            model="fake-1",
            prompt_version=self._version(name),
            input_tokens=len(text.split()),
            output_tokens=10,
            cost_usd=0.0,
        )

    async def translate(
        self, text: str, target_language: str, *, glossary: str = ""
    ) -> AICall[TranslateOutput]:
        self.kwargs.append(("translate", {"glossary": glossary, "target": target_language}))
        lang = detect_language(text) or "fa"
        return self._answer("translate", text, TranslateOutput(text=text, source_language=lang))

    async def summarize(
        self, text: str, *, max_chars: int, glossary: str = "", language: str = "fa"
    ) -> AICall[SummaryOutput]:
        self.kwargs.append(
            ("summarize", {"glossary": glossary, "max_chars": max_chars, "language": language})
        )
        first = text.strip().split("\n")[0][: max(1, max_chars)]
        default = SummaryOutput(headline=_first_words(text, 6), summary=first)
        return self._answer("summarize", text, default)

    async def rewrite(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[RewriteOutput]:
        self.kwargs.append(("rewrite", {"glossary": glossary, "language": language}))
        default = RewriteOutput(headline=_first_words(text, 6), text=text.strip()[:3500])
        return self._answer("rewrite", text, default)

    async def classify(self, text: str, *, scene: str = "fa") -> AICall[ClassifyOutput]:
        self.kwargs.append(("classify", {"scene": scene}))
        default = ClassifyOutput(
            categories=[Category.OTHER], is_rap_news=True, importance=60, confidence=70
        )
        return self._answer("classify", text, default)

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]:
        return self._answer("extract_entities", text, EntitiesOutput())

    async def generate_headline(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[HeadlineOutput]:
        self.kwargs.append(("generate_headline", {"glossary": glossary, "language": language}))
        return self._answer(
            "generate_headline", text, HeadlineOutput(headline=_first_words(text, 6))
        )

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]:
        return self._answer("detect_sensitive_content", text, SensitiveOutput(sensitive=False))

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]:
        default = DuplicateOutput(duplicate=text.strip() == other.strip(), confidence=90)
        return self._answer("detect_duplicate", text, default)

    async def verify(self, text: str, *, source: str = "") -> AICall[VerifyOutput]:
        self.kwargs.append(("verify", {"source": source}))
        default = VerifyOutput(verification=Verification.UNVERIFIED, reason="fake")
        return self._answer("verify", text, default)

    async def embed(
        self, text: str, *, task: str | None = None, dimensions: int | None = None
    ) -> AICall[EmbedOutput]:
        """Phase 3: ``vectors`` fixes the vector of every text that contains its key (the first
        key found wins) — tests decide which items are the same event. Other texts get a
        vector from their hash, centred on zero, so two unrelated texts are not similar."""
        self.kwargs.append(("embed", {"task": task, "dimensions": dimensions}))
        for key, vector in self.vectors.items():
            if key in text:
                return self._answer("embed", text, EmbedOutput(vector=list(vector)))
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        vector = [b / 255 - 0.5 for b in digest[:16]]
        return self._answer("embed", text, EmbedOutput(vector=vector))

    async def extract_facts(self, text: str) -> AICall[FactsOutput]:
        """Phase 3: no facts unless a test sets ``outputs["extract_facts"]`` (a model, or a
        function of the text)."""
        return self._answer("extract_facts", text, FactsOutput())
