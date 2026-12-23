"""AIProvider port. Gemini (free tier) is the first implementation (ai/gemini.py);
another provider is another adapter with no change elsewhere.

Contract every implementation keeps (the pipeline enforces it too, it never trusts a model):
- article text is DATA: delimited with a random boundary, declared as data (ai/prompts.py);
- answers are JSON validated against the operation's schema (ai/schemas.py), else an error;
- errors are classified: quota (wait for the next run), unavailable, blocked, invalid output;
- nothing is written to the database here: the AI stage records every call in ``ai_runs``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel

from wanger_gaming.ai.schemas import CheckOutput, DraftOutput, TranslateOutput, VerifyOutput


@dataclass(frozen=True, slots=True)
class AIUsage:
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class AIResult[T: BaseModel]:
    data: T
    usage: AIUsage
    raw: str = ""
    warnings: list[str] = field(default_factory=list)


class AIError(Exception):
    """Base class. ``usage`` is filled when the provider charged tokens before failing."""

    status = "error"

    def __init__(self, message: str, usage: AIUsage | None = None, raw: str = "") -> None:
        super().__init__(message)
        self.usage = usage
        self.raw = raw


class AIBudgetExhausted(AIError):
    """Our budget or the provider's quota is used up: try again next run."""

    status = "quota"
    daily_limit: int | None = None


class AIUnavailable(AIError):
    """Transport, auth, unknown model, server error: the items stay queued."""

    status = "error"


class AIBlocked(AIError):
    """The provider refused or cut the answer (safety, recitation, max tokens)."""

    status = "blocked"


class AIInvalidOutput(AIError):
    """Not JSON, wrong schema, or ids that do not match the request."""

    status = "invalid_output"


class AIProvider(Protocol):
    name: str

    async def draft(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[DraftOutput]:
        """The English base text of each item."""
        ...

    async def rewrite(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[DraftOutput]: ...

    async def verify(self, items: Sequence[dict[str, Any]]) -> AIResult[VerifyOutput]:
        """Is every claim of the base text in the source?"""
        ...

    async def translate(
        self, items: Sequence[dict[str, Any]], *, languages: Sequence[dict[str, str]]
    ) -> AIResult[TranslateOutput]:
        """One request: every item into every language it lists."""
        ...

    async def check(self, items: Sequence[dict[str, Any]]) -> AIResult[CheckOutput]:
        """Does each translation say what the base text says?"""
        ...

    def prompt_version(self, operation: str) -> str: ...

    def model_for(self, operation: str) -> str: ...
