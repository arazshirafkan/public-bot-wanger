"""A pydantic model as the self-contained JSON Schema sent with a request and put into the prompt
(references inlined, titles and defaults dropped)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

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
