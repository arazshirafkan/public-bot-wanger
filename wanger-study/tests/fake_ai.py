"""A deterministic AIProvider for tests (no network, no real AI): one faithful Persian sentence per
item unless a test asks for something else."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from wanger_study.core.ai.provider import AIResult, AIUsage


def says(text: str, *evidence: str) -> dict[str, Any]:
    return {"text": text, "evidence": list(evidence)}


@dataclass
class FakeAI:
    name: str = "fake"
    #: substring of the source text → fields that replace the generic draft's
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    rewrites: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Persian sentences the verifier does not support
    unsupported: set[str] = field(default_factory=set)
    #: substrings of the source text the model "forgets" to answer / to check
    missing: set[str] = field(default_factory=set)
    unchecked: set[str] = field(default_factory=set)
    failures: dict[str, list[Exception]] = field(default_factory=dict)
    calls: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)

    def fail(self, operation: str, exc: Exception) -> None:
        self.failures.setdefault(operation, []).append(exc)

    def count(self, operation: str) -> int:
        return sum(1 for name, _ in self.calls if name == operation)

    def prompt_version(self, operation: str) -> str:
        return f"{operation}_fake_v1"

    def model_for(self, operation: str) -> str:
        return "fake-model"

    async def generate[T: BaseModel](
        self, operation: str, items: Sequence[dict[str, Any]], output: type[T]
    ) -> AIResult[T]:
        self.calls.append((operation, list(items)))
        if queue := self.failures.get(operation):
            raise queue.pop(0)
        answer = self._verify if operation == "verify" else self._draft
        table = self.rewrites if operation == "rewrite" else self.drafts
        out = [answer(item, table) for item in items]
        data = output.model_validate({"items": [item for item in out if item]})
        return AIResult(data, AIUsage("fake-model", f"{operation}_fake_v1", 100, 50), "{}")

    def _draft(self, item: dict[str, Any], table: dict[str, Any]) -> dict[str, Any] | None:
        text = item["source_text"]
        if any(part in text for part in self.missing):
            return None
        headline = text.split("\n", 1)[0]
        draft = {
            "id": item["id"],
            "title": says("خبر تازه از این نهاد", headline),
            "summary": [says("این نهاد خبر تازه‌ای منتشر کرده است.", headline)],
        }
        for part, fields in table.items():
            if part in text:
                draft |= fields
        return draft

    def _verify(self, item: dict[str, Any], _table: dict[str, Any]) -> dict[str, Any] | None:
        if any(part in item["source_text"] for part in self.unchecked):
            return None
        return {
            "id": item["id"],
            "statements": [
                {"index": s["index"], "supported": s["text"] not in self.unsupported}
                for s in item["statements"]
            ],
        }
