"""The ``AIProvider`` port (spec §9). Phase 1 ships no real provider: ``NoAIProvider`` raises
``AIUnavailable`` and REWRITE / SUMMARIZE / SMART posts wait for a human; tests inject
``FakeAIProvider``. Every output is a Pydantic model — an answer that does not validate is a
failure, never published (docs/DECISIONS.md D-07)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from wanger_rapnews.enums import Category, Verification


class AIUnavailable(Exception):
    """No provider (or no key): the post goes to a human."""


class AIFailed(Exception):
    """The provider answered badly (timeout, invalid JSON, schema error) after every retry."""


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TranslateOutput(_Out):
    text: str = Field(min_length=1, max_length=8000)
    source_language: str = Field(min_length=2, max_length=8)


class SummaryOutput(_Out):
    headline: str = Field(min_length=1, max_length=150)
    summary: str = Field(min_length=1, max_length=3500)


class RewriteOutput(_Out):
    headline: str = Field(min_length=1, max_length=150)
    text: str = Field(min_length=1, max_length=3500)


class ClassifyOutput(_Out):
    categories: list[Category]
    is_rap_news: bool
    importance: int = Field(ge=0, le=100)
    confidence: int = Field(ge=0, le=100)


class EntitiesOutput(_Out):
    artists: list[str] = []
    works: list[str] = []
    labels: list[str] = []
    events: list[str] = []


class HeadlineOutput(_Out):
    headline: str = Field(min_length=1, max_length=150)


class SensitiveOutput(_Out):
    sensitive: bool
    topics: list[str] = []
    reason: str = ""


class DuplicateOutput(_Out):
    duplicate: bool
    confidence: int = Field(ge=0, le=100)


class VerifyOutput(_Out):
    verification: Verification
    reason: str = ""


class EmbedOutput(_Out):
    vector: list[float] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class AICall[T: BaseModel]:
    """One answer plus what ``ai_runs`` records."""

    output: T
    model: str
    prompt_version: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


class AIProvider(Protocol):
    name: str

    async def translate(self, text: str, target_language: str) -> AICall[TranslateOutput]: ...

    async def summarize(self, text: str, *, max_chars: int) -> AICall[SummaryOutput]: ...

    async def rewrite(self, text: str) -> AICall[RewriteOutput]: ...

    async def classify(self, text: str) -> AICall[ClassifyOutput]: ...

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]: ...

    async def generate_headline(self, text: str) -> AICall[HeadlineOutput]: ...

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]: ...

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]: ...

    async def verify(self, text: str) -> AICall[VerifyOutput]: ...

    async def embed(self, text: str) -> AICall[EmbedOutput]: ...


class NoAIProvider:
    """Phase 1 default (``ai.provider: none``)."""

    name = "none"

    async def translate(self, text: str, target_language: str) -> AICall[TranslateOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def summarize(self, text: str, *, max_chars: int) -> AICall[SummaryOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def rewrite(self, text: str) -> AICall[RewriteOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def classify(self, text: str) -> AICall[ClassifyOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def generate_headline(self, text: str) -> AICall[HeadlineOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def verify(self, text: str) -> AICall[VerifyOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")

    async def embed(self, text: str) -> AICall[EmbedOutput]:
        raise AIUnavailable("no AI provider is configured (Phase 1)")
