# Based on wanger-news/src/wanger_news/ai/gemini.py (docs/DECISIONS.md D-01, D-21): the same
# REST call, headers, safety settings, model fallback and error mapping, for this bot's
# ``AIProvider`` port (one text in, one validated model out) and its ``PromptBook``.
"""Google Gemini over REST (``models/{model}:generateContent``), JSON answers only.

- The API key goes in the ``x-goog-api-key`` header, never in a URL, and never in an error.
- ``responseMimeType=application/json`` plus the schema (``responseJsonSchema``); the schema is
  also described in the prompt, so if the API refuses the schema field we retry once without it.
- 429 → ``AIBudgetExhausted``; timeouts, network errors and 5xx → ``AIFailed`` (``AIService``
  retries with backoff); a bad key, a missing model → ``AIUnavailable`` (a human decides);
  safety / recitation blocks and cut answers → ``AIBlocked`` (a human decides).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from wanger_rapnews.ai.prompts import PromptBook
from wanger_rapnews.ai.provider import (
    AIBlocked,
    AIBudgetExhausted,
    AICall,
    AIFailed,
    AIUnavailable,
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
from wanger_rapnews.config.models import AIConfig, LanguagesConfig

SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)
#: news about arrests and diss tracks must be summarisable; only high-probability harm is blocked
SAFETY_THRESHOLD = "BLOCK_ONLY_HIGH"
#: the fixed system instruction; the rules for each operation — and the channel's language and
#: rap scene (D-26) — are in its prompt file
SYSTEM = (
    "You are a careful editor of a news channel about rap music. You only restate facts that "
    "are written in the data you are given, and you answer with one JSON object."
)
NO_TERMS = "(none)"
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
#: server errors that mean "this model is busy": another model may answer
OVERLOADED = (500, 503, 504)
_DROP = {"title", "default"}
log = logging.getLogger("wanger_rapnews.ai")

#: languages that are not a destination language (``languages.yaml`` names those)
LANGUAGE_NAMES = {"fa": "Persian (فارسی)", "en": "English"}


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """A self-contained JSON Schema (references inlined, titles and defaults dropped)."""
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
                    out[key] = {name: inline(sub) for name, sub in value.items()}
                elif key not in _DROP:
                    out[key] = inline(value)
            return out
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    result = inline(raw)
    assert isinstance(result, dict)
    return result


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"gemini {status}: {message}")
        self.status = status


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: SecretStr,
        http: httpx.AsyncClient,
        cfg: AIConfig,
        prompts: PromptBook,
        languages: LanguagesConfig | None = None,
    ) -> None:
        self._key = api_key
        self._http = http
        self._cfg = cfg
        self._prompts = prompts
        self._languages = languages or LanguagesConfig()
        self._schema_field_ok = cfg.schema_mode == "json_schema"
        self._thinking_ok = bool(cfg.thinking_level)

    # ---------------------------------------------------------------- operations
    def _writes_in(self, language: str) -> dict[str, str]:
        """The prompt values for an answer written in ``language`` (D-26)."""
        if language in self._languages.languages:
            pack = self._languages.languages[language]
            return {"target_language": pack.ai_name, "quote_mark": pack.quote_mark}
        default = self._languages.pack(None)
        name = LANGUAGE_NAMES.get(language, language)
        return {"target_language": name, "quote_mark": default.quote_mark}

    async def translate(
        self, text: str, target_language: str, *, glossary: str = ""
    ) -> AICall[TranslateOutput]:
        return await self._call(
            "translate",
            text,
            TranslateOutput,
            glossary=glossary,
            **self._writes_in(target_language),
        )

    async def summarize(
        self, text: str, *, max_chars: int, glossary: str = "", language: str = "fa"
    ) -> AICall[SummaryOutput]:
        return await self._call(
            "summarize",
            text,
            SummaryOutput,
            max_chars=str(max_chars),
            glossary=glossary,
            **self._writes_in(language),
        )

    async def rewrite(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[RewriteOutput]:
        return await self._call(
            "rewrite", text, RewriteOutput, glossary=glossary, **self._writes_in(language)
        )

    async def classify(self, text: str, *, scene: str = "fa") -> AICall[ClassifyOutput]:
        return await self._call(
            "classify", text, ClassifyOutput, scene=self._languages.pack(scene).scene
        )

    async def extract_entities(self, text: str) -> AICall[EntitiesOutput]:
        return await self._call("extract_entities", text, EntitiesOutput)

    async def generate_headline(
        self, text: str, *, glossary: str = "", language: str = "fa"
    ) -> AICall[HeadlineOutput]:
        return await self._call(
            "generate_headline",
            text,
            HeadlineOutput,
            glossary=glossary,
            **self._writes_in(language),
        )

    async def detect_sensitive_content(self, text: str) -> AICall[SensitiveOutput]:
        return await self._call("detect_sensitive_content", text, SensitiveOutput)

    async def detect_duplicate(self, text: str, other: str) -> AICall[DuplicateOutput]:
        pair = f"EARLIER POST:\n{other}\n\nNEW POST:\n{text}"
        return await self._call("detect_duplicate", pair, DuplicateOutput)

    async def verify(self, text: str, *, source: str = "") -> AICall[VerifyOutput]:
        return await self._call(
            "verify", text, VerifyOutput, source_reliability=source or "unknown"
        )

    async def embed(
        self, text: str, *, task: str | None = None, dimensions: int | None = None
    ) -> AICall[EmbedOutput]:
        model = self._cfg.embedding_model
        url = f"{self._cfg.api_base}/models/{model}:embedContent"
        body: dict[str, Any] = {
            "model": f"models/{model}",
            "content": {"parts": [{"text": text}]},
        }
        if task:  # Phase 3: CLUSTERING vectors, smaller when asked (outputDimensionality)
            body["taskType"] = task
        if dimensions:
            body["outputDimensionality"] = dimensions
        data = await self._post_mapped(url, body)
        try:
            vector = [float(v) for v in data["embedding"]["values"]]
        except (KeyError, TypeError, ValueError):
            raise AIFailed("gemini embedding: unexpected answer") from None
        return AICall(EmbedOutput(vector=vector), model, "embed.v1", None, None, None)

    async def extract_facts(self, text: str) -> AICall[FactsOutput]:
        return await self._call("extract_facts", text, FactsOutput)

    # ---------------------------------------------------------------- transport
    async def _call[T: BaseModel](
        self, operation: str, text: str, output: type[T], **values: str
    ) -> AICall[T]:
        prompt = self._prompts.get(operation)
        if "glossary" in values or "{glossary}" in prompt.template:
            values["glossary"] = values.get("glossary") or NO_TERMS
        rendered = prompt.render(text, **values)
        generation: dict[str, Any] = {
            "temperature": self._cfg.temperature,
            "maxOutputTokens": self._cfg.max_output_tokens,
            "responseMimeType": "application/json",
        }
        if self._thinking_ok and self._cfg.thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": self._cfg.thinking_level}
        if self._schema_field_ok:
            generation["responseJsonSchema"] = json_schema(output)
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": rendered}]}],
            "generationConfig": generation,
            "safetySettings": [
                {"category": c, "threshold": SAFETY_THRESHOLD} for c in SAFETY_CATEGORIES
            ],
        }
        models = [self._cfg.model, *(m for m in self._cfg.fallback_models if m != self._cfg.model)]
        answer: dict[str, Any] = {}
        used = models[0]
        for n, model in enumerate(models):
            used = model
            url = f"{self._cfg.api_base}/models/{model}:generateContent"
            try:
                try:
                    answer = await self._post(url, body)
                except _HttpError as exc:
                    if exc.status != 400 or not self._drop_unsupported(str(exc), generation):
                        raise
                    answer = await self._post(url, body)
                break
            except _HttpError as exc:
                if exc.status in OVERLOADED and n + 1 < len(models):
                    log.warning(
                        "ai_model_overloaded", extra={"model": model, "next": models[n + 1]}
                    )
                    continue
                raise self._mapped(exc) from None
        input_tokens, output_tokens, cost = self._usage(answer)
        raw = self._text(answer)
        try:
            parsed = output.model_validate_json(_FENCE.sub("", raw).strip())
        except (ValidationError, ValueError) as exc:
            raise AIFailed(
                f"{operation}: answer does not match the schema: {str(exc)[:300]}"
            ) from None
        return AICall(parsed, used, prompt.version, input_tokens, output_tokens, cost)

    def _drop_unsupported(self, error: str, generation: dict[str, Any]) -> bool:
        """A 400 about an optional field we send: drop it and retry once (the schema is also in
        the prompt, and the thinking level is only a cost optimisation)."""
        text = error.lower()
        if "schema" in text and "responseJsonSchema" in generation:
            self._schema_field_ok = False
            generation.pop("responseJsonSchema")
            return True
        if "thinking" in text and "thinkingConfig" in generation:
            self._thinking_ok = False
            generation.pop("thinkingConfig")
            return True
        return False

    async def _post_mapped(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._post(url, body)
        except _HttpError as exc:
            raise self._mapped(exc) from None

    @staticmethod
    def _mapped(exc: _HttpError) -> Exception:
        if exc.status == 429:
            return AIBudgetExhausted(f"gemini quota: {exc}")
        if exc.status in (401, 403):
            return AIUnavailable(f"gemini auth ({exc.status}): check the API key")
        if exc.status == 404:
            return AIUnavailable("gemini: model or method not found")
        return AIFailed(str(exc))

    async def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "x-goog-api-key": self._key.get_secret_value(),
            "content-type": "application/json",
        }
        try:
            resp = await self._http.post(
                url, json=body, headers=headers, timeout=self._cfg.timeout_seconds
            )
        except httpx.TimeoutException:
            raise AIFailed("gemini: timeout") from None
        except httpx.TransportError as exc:
            raise AIFailed(f"gemini: {type(exc).__name__}") from None
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                raise AIFailed("gemini: answer is not JSON") from None
            if not isinstance(data, dict):
                raise AIFailed("gemini: unexpected answer")
            return data
        if resp.status_code == 429:
            error = AIBudgetExhausted(f"gemini quota: {_error_message(resp)}")
            error.daily_limit = _daily_limit(resp)
            raise error
        raise _HttpError(resp.status_code, _error_message(resp))

    def _usage(self, answer: dict[str, Any]) -> tuple[int, int, float]:
        meta = answer.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        output_tokens = int(meta.get("candidatesTokenCount") or 0)
        thinking = int(meta.get("thoughtsTokenCount") or 0)
        cost = (
            prompt_tokens * self._cfg.price_input_per_million
            + (output_tokens + thinking) * self._cfg.price_output_per_million
        ) / 1_000_000
        return prompt_tokens, output_tokens + thinking, round(cost, 6)

    @staticmethod
    def _text(answer: dict[str, Any]) -> str:
        feedback = answer.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise AIBlocked(f"gemini blocked the prompt: {feedback['blockReason']}")
        candidates = answer.get("candidates") or []
        if not candidates:
            raise AIBlocked("gemini returned no candidate")
        candidate = candidates[0]
        reason = candidate.get("finishReason", "STOP")
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
        if reason != "STOP":
            kind = "truncated (MAX_TOKENS)" if reason == "MAX_TOKENS" else f"blocked ({reason})"
            raise AIBlocked(f"gemini answer {kind}")
        if not text.strip():
            raise AIFailed("gemini returned an empty answer")
        return text


def _daily_limit(resp: httpx.Response) -> int | None:
    """The per-day request quota stated in a 429 answer (google.rpc.QuotaFailure), if any."""
    try:
        details = resp.json().get("error", {}).get("details", [])
    except (ValueError, AttributeError):
        return None
    for detail in details if isinstance(details, list) else []:
        for violation in (detail or {}).get("violations", []) or []:
            quota_id = str(violation.get("quotaId", ""))
            value = str(violation.get("quotaValue", ""))
            if "PerDay" in quota_id and value.isdigit():
                return int(value)
    return None


def _error_message(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error", {})
        if isinstance(error, list):  # some endpoints wrap errors in a list
            error = error[0].get("error", {}) if error else {}
        text = f"{error.get('status', '')} {error.get('message', '')}".strip()
    except (ValueError, AttributeError):
        text = resp.text
    return json.dumps(text[:300], ensure_ascii=False)[1:-1]
