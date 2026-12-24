"""The ``AIProvider`` port (spec §9). Phase 1 shipped no real provider: ``NoAIProvider`` raises
``AIUnavailable`` and REWRITE / SUMMARIZE / SMART posts wait for a human; tests inject
``FakeAIProvider``. Phase 2 adds Google Gemini (``ai/gemini.py``, chosen in config, D-21).
Every output is a Pydantic model — an answer that does not validate is a failure, never
published (docs/DECISIONS.md D-07)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from wanger_rapnews.enums import (
    Category,
    ClaimKind,
    ClaimSlot,
    EntityRole,
    Stance,
    Verification,
    WorkKind,
)


class AIUnavailable(Exception):
    """No provider (or no key): the post goes to a human."""


class AIBudgetExhausted(AIUnavailable):
    """Phase 2 (D-21): this bot's daily call budget, or the provider's quota (HTTP 429), is
    used up. Public-source articles wait (``ai.budget_retry_minutes``); a channel post goes to
    a human as with ``AIUnavailable``. ``daily_limit``: the provider's stated per-day quota."""

    daily_limit: int | None = None


class AIFailed(Exception):
    """The provider answered badly (timeout, invalid JSON, schema error) after every retry."""


class AIBlocked(AIFailed):
    """Phase 2: the provider refused or cut the answer (safety block, recitation, max tokens).
    Not retried: a human decides."""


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


# ---------------------------------------------------------------- Phase 3 (D-32, D-34)


class FactArtist(_Out):
    name: str = Field(min_length=1, max_length=100)
    role: EntityRole = EntityRole.MENTIONED


class FactWork(_Out):
    title: str = Field(min_length=1, max_length=300)
    kind: WorkKind
    artist: str | None = Field(None, max_length=100)
    # ---- Phase 4 release intelligence (D-40): each only as the source writes it, and only
    # when ``quote`` (copied word for word, and naming the work) holds it
    status: Literal["released", "announced"] | None = None
    release_date: str | None = Field(None, max_length=80)
    featured: list[str] = Field(default_factory=list, max_length=10)
    producers: list[str] = Field(default_factory=list, max_length=10)
    label: str | None = Field(None, max_length=100)
    platforms: list[str] = Field(default_factory=list, max_length=10)
    quote: str | None = Field(None, max_length=600)


class FactClaim(_Out):
    """One checkable statement: ``quote`` is copied word for word from the source and holds
    ``value``; both are checked against the source text before anything is stored."""

    kind: ClaimKind
    slot: ClaimSlot
    value: str | None = Field(None, max_length=300)
    quote: str = Field(min_length=2, max_length=600)
    stance: Stance = Stance.SUPPORTS
    #: the source itself calls it a rumour / unconfirmed / a claim
    rumor: bool = False
    attributed_to: str | None = Field(None, max_length=200)
    #: the headline fact of the text
    main: bool = False


class FactsOutput(_Out):
    """Entities and claims of one item (Phase 3): names exactly as written in the source."""

    artists: list[FactArtist] = Field(default_factory=list, max_length=50)
    labels: list[str] = Field(default_factory=list, max_length=20)
    works: list[FactWork] = Field(default_factory=list, max_length=20)
    #: named events: festivals, tours, award shows
    events: list[str] = Field(default_factory=list, max_length=10)
    claims: list[FactClaim] = Field(default_factory=list, max_length=40)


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
    """Phase 2 adds keyword arguments with defaults (callers of Phase 1 are unchanged):
    ``glossary`` — the channel's terms found in the text (D-23), rendered for the prompt;
    ``source`` — what the admins say about the source's reliability (D-20);
    ``language`` — the destination channel's language, the one the answer is written in, and
    ``scene`` — the channel whose rap the relevance question is about (both D-26, ``fa``
    by default)."""

    name: str

    async def translate(
        self, text: str, target_language: str, *, glossary: str = ""
    ) -> AICall[TranslateOutput]: ...

    async def summarize(
        self, text: str, *, max_chars: int, glossary: str = "", language: str = "fa"
    ) -> AICall[SummaryOutput]: ...

    async def rewrite(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[RewriteOutput]: ...

    async def classify(self, text: str, *, scene: str = "fa") -> AICall[ClassifyOutput]: ...

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]: ...

    async def generate_headline(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[HeadlineOutput]: ...

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]: ...

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]: ...

    async def verify(self, text: str, *, source: str = "") -> AICall[VerifyOutput]: ...

    async def embed(
        self, text: str, *, task: str | None = None, dimensions: int | None = None
    ) -> AICall[EmbedOutput]:
        """Phase 3: ``task`` (CLUSTERING …) and ``dimensions`` (a smaller vector)."""
        ...

    async def extract_facts(self, text: str) -> AICall[FactsOutput]:
        """Phase 3 (D-32): entities and claims with verbatim quotes."""
        ...


class NoAIProvider:
    """No AI (``ai.provider: none``, or no API key): every call raises ``AIUnavailable``."""

    name = "none"
    _WHY = "no AI provider is configured"

    async def translate(
        self, text: str, target_language: str, *, glossary: str = ""
    ) -> AICall[TranslateOutput]:
        raise AIUnavailable(self._WHY)

    async def summarize(
        self, text: str, *, max_chars: int, glossary: str = "", language: str = "fa"
    ) -> AICall[SummaryOutput]:
        raise AIUnavailable(self._WHY)

    async def rewrite(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[RewriteOutput]:
        raise AIUnavailable(self._WHY)

    async def classify(self, text: str, *, scene: str = "fa") -> AICall[ClassifyOutput]:
        raise AIUnavailable(self._WHY)

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]:
        raise AIUnavailable(self._WHY)

    async def generate_headline(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[HeadlineOutput]:
        raise AIUnavailable(self._WHY)

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]:
        raise AIUnavailable(self._WHY)

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]:
        raise AIUnavailable(self._WHY)

    async def verify(self, text: str, *, source: str = "") -> AICall[VerifyOutput]:
        raise AIUnavailable(self._WHY)

    async def embed(
        self, text: str, *, task: str | None = None, dimensions: int | None = None
    ) -> AICall[EmbedOutput]:
        raise AIUnavailable(self._WHY)

    async def extract_facts(self, text: str) -> AICall[FactsOutput]:
        raise AIUnavailable(self._WHY)
