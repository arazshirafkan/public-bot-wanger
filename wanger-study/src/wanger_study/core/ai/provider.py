"""The AI port. Gemini (free tier) is the first adapter (gemini.py); another provider is another
adapter with no change elsewhere.

Contract every implementation keeps (the pipeline checks the answers again):
- the items are DATA: delimited with a random boundary and declared as data (prompts.py);
- the answer is JSON validated against the operation's schema, else an error;
- errors are classified: quota (wait for the next run), unavailable, blocked, invalid output.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class AIUsage:
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


@dataclass(frozen=True, slots=True)
class AIResult[T: BaseModel]:
    data: T
    usage: AIUsage
    raw: str = ""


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
    """Not JSON, or not the schema."""

    status = "invalid_output"


class AIProvider(Protocol):
    name: str

    async def generate[T: BaseModel](
        self, operation: str, items: Sequence[dict[str, Any]], output: type[T]
    ) -> AIResult[T]: ...

    def prompt_version(self, operation: str) -> str: ...

    def model_for(self, operation: str) -> str: ...
