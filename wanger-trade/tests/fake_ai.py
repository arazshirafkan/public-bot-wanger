"""A deterministic AIProvider for tests (no network, no real AI): faithful Persian drafts unless a
test asks for something else. Adapted from the core's FakeAI."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_trade.ai.provider import AIResult, AIUsage
from wanger_trade.ai.schemas import (
    CheckTranslationOutput,
    SummarizeOutput,
    TranslateOutput,
    VerifyOutput,
)

GENERIC: dict[str, Any] = {
    "title": "عنوان فارسی آزمایشی",
    "summary": "متن خلاصهٔ آزمایشی بر اساس همین منبع است.",
    "event_type": "other",  # the rules' event type stands
    "importance": {"significance": 6, "market_impact": 5, "international_scope": 5},
}


def evidence_from(text: str, words: int = 6) -> str:
    """A verbatim excerpt: the first words of the source text."""
    return " ".join(re.sub(r"\s+", " ", text).strip().split(" ")[:words])


@dataclass
class FakeAI:
    name: str = "fake"
    #: substring of the source text → draft fields that replace the generic ones
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: substring of the source text → fields used by the rewrite instead
    rewrites: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: substring of the source text → statements the verifier calls unsupported
    unsupported: dict[str, list[str]] = field(default_factory=dict)
    #: substring of the source text → the model "forgets" this item
    missing: set[str] = field(default_factory=set)
    #: language name → title and summary of its translation
    translations: dict[str, dict[str, str]] = field(default_factory=dict)
    #: language name → problems the translation check reports
    translation_problems: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, list[Exception]] = field(default_factory=dict)
    calls: list[tuple[str, list[str]]] = field(default_factory=list)
    payloads: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)

    def fail(self, operation: str, exc: Exception) -> None:
        self.failures.setdefault(operation, []).append(exc)

    def prompt_version(self, operation: str) -> str:
        return f"{operation}_fake_v1"

    def model_for(self, operation: str) -> str:
        return "fake-model"

    def count(self, operation: str) -> int:
        return sum(1 for op, _ in self.calls if op == operation)

    def _usage(self, operation: str) -> AIUsage:
        return AIUsage(
            model="fake-model",
            prompt_version=self.prompt_version(operation),
            input_tokens=100,
            output_tokens=50,
            cost_usd=0.0,
        )

    def _check(self, operation: str, items: Sequence[dict[str, Any]]) -> None:
        self.calls.append((operation, [str(i["id"]) for i in items]))
        self.payloads.append((operation, [dict(i) for i in items]))
        queue = self.failures.get(operation)
        if queue:
            raise queue.pop(0)

    @staticmethod
    def _match(table: dict[str, Any], text: str) -> Any:
        return next((v for k, v in table.items() if k in text), None)

    @staticmethod
    def _text(item: dict[str, Any]) -> str:
        return str(item.get("text") or item.get("source_text") or "")

    def _draft(self, item: dict[str, Any], table: dict[str, dict[str, Any]]) -> dict[str, Any]:
        text = self._text(item)
        draft: dict[str, Any] = {
            **GENERIC,
            "id": item["id"],
            "claims": [{"text": "ادعای اصلی خبر", "evidence": evidence_from(text)}],
        }
        override = self._match(table, text) or {}
        draft.update({k: self._fill(v, text) for k, v in override.items()})
        return draft

    def _fill(self, value: Any, text: str) -> Any:
        """``$E`` → the first words of the source (a verbatim excerpt)."""
        if isinstance(value, str):
            return value.replace("$E", evidence_from(text))
        if isinstance(value, dict):
            return {k: self._fill(v, text) for k, v in value.items()}
        if isinstance(value, list):
            return [self._fill(v, text) for v in value]
        return value

    async def summarize(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[SummarizeOutput]:
        self._check("summarize", items)
        answers = [
            self._draft(i, self.drafts)
            for i in items
            if not any(m in self._text(i) for m in self.missing)
        ]
        return AIResult(
            SummarizeOutput.model_validate({"articles": answers}), self._usage("summarize")
        )

    async def rewrite(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[SummarizeOutput]:
        self._check("rewrite", items)
        answers = []
        for item in items:
            text = self._text(item)
            fix = self._match(self.rewrites, text)
            if fix is None:  # no rewrite configured: the generic faithful draft
                answers.append(self._draft({**item}, {}))
            else:
                answers.append(self._draft(item, {text: fix}))
        return AIResult(
            SummarizeOutput.model_validate({"articles": answers}), self._usage("rewrite")
        )

    async def verify(self, items: Sequence[dict[str, Any]]) -> AIResult[VerifyOutput]:
        self._check("verify", items)
        answers = []
        for item in items:
            draft = item.get("draft") or {}
            body = f"{draft.get('title', '')} {draft.get('summary', '')}"
            # only statements really in the draft: a rewrite that drops them passes
            listed = self._match(self.unsupported, self._text(item)) or []
            statements = [s for s in listed if s in body]
            answers.append(
                {
                    "id": item["id"],
                    "claims": [
                        {"index": c["index"], "supported": True} for c in item.get("claims", [])
                    ],
                    "unsupported_statements": list(statements),
                }
            )
        return AIResult(VerifyOutput.model_validate({"articles": answers}), self._usage("verify"))

    async def translate(self, items: Sequence[dict[str, Any]]) -> AIResult[TranslateOutput]:
        self._check("translate", items)
        answers = [
            {"id": i["id"], **self.translations[i["language"]]}
            for i in items
            if i["language"] in self.translations
        ]
        return AIResult(
            TranslateOutput.model_validate({"translations": answers}), self._usage("translate")
        )

    async def check_translation(
        self, items: Sequence[dict[str, Any]]
    ) -> AIResult[CheckTranslationOutput]:
        self._check("check_translation", items)
        answers = []
        for item in items:
            problems = self.translation_problems.get(item["language"], [])
            answers.append({"id": item["id"], "ok": not problems, "problems": problems})
        return AIResult(
            CheckTranslationOutput.model_validate({"translations": answers}),
            self._usage("check_translation"),
        )
