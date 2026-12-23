"""An offline AIProvider: scripted base texts, and a table of hand-written translations.

Nothing here is a real AI answer. ``failures`` holds errors to raise, per operation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from pydantic import BaseModel

from wanger_gaming.ai.provider import AIError, AIResult, AIUsage
from wanger_gaming.ai.schemas import CheckOutput, DraftOutput, TranslateOutput, VerifyOutput

Texts = dict[str, tuple[str, str]]  # language → (title, summary)


class FakeAI:
    name = "fake"

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.failures: dict[str, list[AIError]] = {}
        #: a piece of the source title → fields of the draft
        self.drafts: dict[str, dict[str, Any]] = {}
        self.rewrites: dict[str, dict[str, Any]] = {}
        self.unsupported: dict[str, list[str]] = {}  # a piece of the title → statements
        self.translations: dict[str, Texts] = {}  # English title → texts
        self.unfaithful: set[str] = set()  # languages the checker rejects
        self.silent: set[str] = set()  # languages the translator leaves out
        self.versions = {"translate": "translate_v1"}
        self.fallback: Callable[[str, dict[str, Any]], tuple[str, str]] | None = None

    def prompt_version(self, operation: str) -> str:
        return self.versions.get(operation, f"{operation}_v1")

    def model_for(self, operation: str) -> str:
        return "fake-model"

    def count(self, operation: str) -> int:
        return sum(1 for op, _ in self.calls if op == operation)

    def _start(self, operation: str, items: Sequence[dict[str, Any]]) -> None:
        self.calls.append((operation, [dict(i) for i in items]))
        queue = self.failures.get(operation)
        if queue:
            raise queue.pop(0)

    def _result[T: BaseModel](self, operation: str, data: T) -> AIResult[T]:
        usage = AIUsage(
            model="fake-model",
            prompt_version=self.prompt_version(operation),
            input_tokens=100,
            output_tokens=50,
        )
        return AIResult(data, usage)

    @staticmethod
    def _of(table: dict[str, Any], text: str) -> Any:
        return next((v for k, v in table.items() if k in text), None)

    async def draft(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[DraftOutput]:
        self._start("draft", items)
        return self._result("draft", self._drafted(items, self.drafts))

    async def rewrite(
        self, items: Sequence[dict[str, Any]], *, event_types: Sequence[str]
    ) -> AIResult[DraftOutput]:
        self._start("rewrite", items)
        return self._result("rewrite", self._drafted(items, self.rewrites))

    def _drafted(
        self, items: Sequence[dict[str, Any]], table: dict[str, dict[str, Any]]
    ) -> DraftOutput:
        out = []
        for item in items:
            title, _, body = str(item["text"]).partition("\n\n")
            found = self._of(table, title)
            if found is None:  # the source's own words: always supported
                found = {
                    "title": title,
                    "summary": body or title,
                    "claims": [{"text": title, "evidence": title}],
                }
            out.append({"id": item["id"], **found})
        return DraftOutput.model_validate({"items": out})

    async def verify(self, items: Sequence[dict[str, Any]]) -> AIResult[VerifyOutput]:
        self._start("verify", items)
        out = [
            {
                "id": i["id"],
                "claims": [{"index": c["index"], "supported": True} for c in i["claims"]],
                "unsupported_statements": self._of(self.unsupported, i["draft"]["title"]) or [],
            }
            for i in items
        ]
        return self._result("verify", VerifyOutput.model_validate({"items": out}))

    async def translate(
        self, items: Sequence[dict[str, Any]], *, languages: Sequence[dict[str, str]]
    ) -> AIResult[TranslateOutput]:
        self._start("translate", items)
        out = []
        for item in items:
            table = self.translations.get(item["title"], {})
            for language in item["languages"]:
                if language in self.silent:
                    continue
                text = table.get(language)
                if text is None and self.fallback is not None:
                    text = self.fallback(language, item)
                if text is not None:
                    out.append(
                        {"id": item["id"], "language": language}
                        | {"title": text[0], "summary": text[1]}
                    )
        return self._result("translate", TranslateOutput.model_validate({"translations": out}))

    async def check(self, items: Sequence[dict[str, Any]]) -> AIResult[CheckOutput]:
        self._start("check", items)
        out = [
            {
                "id": i["id"],
                "language": t["language"],
                "faithful": t["language"] not in self.unfaithful,
                "problem": "adds a cause" if t["language"] in self.unfaithful else "",
            }
            for i in items
            for t in i["translations"]
        ]
        return self._result("check", CheckOutput.model_validate({"checks": out}))
