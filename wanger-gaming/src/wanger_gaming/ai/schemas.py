"""What each AI operation must answer (validated with Pydantic; anything else is a failure).

``json_schema`` turns a model into the self-contained JSON Schema sent with the request and
written into the prompt (references inlined, titles and defaults dropped).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from wanger_gaming.domain.base_text import BaseDraft


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class DraftedItem(BaseDraft):
    id: str


class DraftOutput(_Model):
    items: list[DraftedItem]


class ClaimVerdict(_Model):
    index: int = Field(ge=0)
    supported: bool
    reason: str = ""


class VerifiedItem(_Model):
    id: str
    claims: list[ClaimVerdict] = []
    unsupported_statements: list[str] = []


class VerifyOutput(_Model):
    items: list[VerifiedItem]


class TranslatedText(_Model):
    id: str
    language: str
    title: str
    summary: str


class TranslateOutput(_Model):
    translations: list[TranslatedText]


class CheckedText(_Model):
    id: str
    language: str
    faithful: bool
    problem: str = ""


class CheckOutput(_Model):
    checks: list[CheckedText]


_DROP = {"title", "default"}


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(defs[node["$ref"].rsplit("/", 1)[-1]])
            if "anyOf" in node:  # Optional[X] → X (absence is allowed by "required")
                options = [o for o in node["anyOf"] if o.get("type") != "null"]
                if len(options) == 1:
                    merged = {**{k: v for k, v in node.items() if k != "anyOf"}, **options[0]}
                    return inline(merged)
            out = {}
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    out[key] = {name: inline(sub) for name, sub in value.items()}  # field names
                elif key not in _DROP:
                    out[key] = inline(value)
            return out
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    result = inline(raw)
    assert isinstance(result, dict)
    return result
