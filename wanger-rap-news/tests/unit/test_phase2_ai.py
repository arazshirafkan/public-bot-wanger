"""Phase 2 AI: the Gemini adapter (httpx MockTransport — never the real API), the daily budget,
the per-minute pace and the admins' switch, terminology, the relevance filter, the
reliability cap and the post-check of translations."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from tests.conftest import ROOT
from tests.fakes import FakeClock, no_sleep
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.gemini import GeminiProvider, json_schema
from wanger_rapnews.ai.postcheck import postcheck
from wanger_rapnews.ai.prompts import PromptBook
from wanger_rapnews.ai.provider import (
    AIBlocked,
    AIBudgetExhausted,
    AIFailed,
    AIUnavailable,
    ClassifyOutput,
    NoAIProvider,
    SensitiveOutput,
    SummaryOutput,
    VerifyOutput,
)
from wanger_rapnews.ai.service import AI_ENABLED_KEY, AIService, quota_day_start
from wanger_rapnews.ai.terminology import Entry, Glossary, TermError, TerminologyService, parse_term
from wanger_rapnews.config.models import (
    AIConfig,
    AppConfig,
    LanguagesConfig,
    RelevanceConfig,
    TerminologyConfig,
)
from wanger_rapnews.enums import Mode, Reliability, SourceScope, Verification
from wanger_rapnews.processing.classify import Classification, Classifier
from wanger_rapnews.processing.relevance import RelevanceFilter
from wanger_rapnews.processing.transform import (
    AI_BLOCKED,
    AI_BUDGET,
    SENSITIVE_AI,
    SENSITIVE_UNCHECKED,
    Transformer,
)
from wanger_rapnews.processing.verification import cap_for, decide
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import AIRun

KEY = "test-key-not-real-1234567890"
PROMPTS = PromptBook.load(ROOT / "prompts")


def gemini_answer(payload: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 5,
        },
        **extra,
    }


def provider(handler: Any, **cfg: Any) -> GeminiProvider:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GeminiProvider(SecretStr(KEY), http, AIConfig(**cfg), PROMPTS)


# ------------------------------------------------------------------ Gemini adapter


async def test_gemini_request_shape_and_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=gemini_answer({"headline": "تیتر", "summary": "خلاصه"}))

    call = await provider(handler).summarize(
        "Hichkas released a new album.", max_chars=300, glossary="- Album → آلبوم"
    )
    request = seen[0]
    assert request.url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url)  # the key is never in a URL
    body = json.loads(request.content)
    prompt = body["contents"][0]["parts"][0]["text"]
    assert "Hichkas released a new album." in prompt
    assert "<<<DATA-" in prompt  # untrusted text between random markers
    assert "- Album → آلبوم" in prompt and "{glossary}" not in prompt
    assert "300 characters" in prompt
    # D-26: the channel's language and its translated-quote mark are in the prompt
    assert "Persian (فارسی)" in prompt and "«ترجمهٔ نقل‌قول اصلی»" in prompt
    assert "{target_language}" not in prompt and "{quote_mark}" not in prompt
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["responseJsonSchema"]["properties"]["headline"]
    assert {s["threshold"] for s in body["safetySettings"]} == {"BLOCK_ONLY_HIGH"}
    assert call.output == SummaryOutput(headline="تیتر", summary="خلاصه")
    assert call.model == "gemini-3.5-flash-lite"
    assert call.prompt_version.startswith("summarize.v3+")
    assert call.input_tokens == 100 and call.output_tokens == 25
    assert call.cost_usd is not None and call.cost_usd > 0


async def test_gemini_empty_glossary_and_verify_source_hint() -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["contents"][0]["parts"][0]["text"])
        return httpx.Response(200, json=gemini_answer({"verification": "reported", "reason": "x"}))

    p = provider(handler)
    await p.verify("text", source="official (the artist's own channel)")
    assert "official (the artist's own channel)" in prompts[0]
    assert "{source_reliability}" not in prompts[0]


async def test_gemini_falls_back_to_the_next_model_when_overloaded() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models.append(request.url.path.rsplit("/", 1)[-1])
        if "flash-lite" in request.url.path:
            return httpx.Response(
                503, json={"error": {"status": "UNAVAILABLE", "message": "high demand"}}
            )
        return httpx.Response(200, json=gemini_answer({"verification": "rumor", "reason": "x"}))

    call = await provider(handler).verify("text")
    assert models == ["gemini-3.5-flash-lite:generateContent", "gemini-3.6-flash:generateContent"]
    assert call.output.verification is Verification.RUMOR
    assert call.model == "gemini-3.6-flash"


async def test_gemini_drops_a_refused_schema_field_once() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "responseJsonSchema" in body["generationConfig"]:
            return httpx.Response(
                400,
                json={"error": {"status": "INVALID_ARGUMENT", "message": "Invalid JSON schema"}},
            )
        return httpx.Response(200, json=gemini_answer({"verification": "reported", "reason": ""}))

    p = provider(handler)
    await p.verify("text")
    await p.verify("text")
    assert len(bodies) == 3  # refused once, then never sent again
    assert "responseJsonSchema" not in bodies[2]["generationConfig"]


@pytest.mark.parametrize(
    ("status", "payload", "error"),
    [
        (
            429,
            {
                "error": {
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "quota",
                    "details": [
                        {
                            "violations": [
                                {
                                    "quotaId": "GenerateRequestsPerDayPerProject",
                                    "quotaValue": "1000",
                                }
                            ]
                        }
                    ],
                }
            },
            AIBudgetExhausted,
        ),
        (401, {"error": {"status": "UNAUTHENTICATED", "message": "bad key"}}, AIUnavailable),
        (404, {"error": {"status": "NOT_FOUND", "message": "no model"}}, AIUnavailable),
        (500, {"error": {"status": "INTERNAL", "message": "boom"}}, AIFailed),
    ],
)
async def test_gemini_error_mapping(
    status: int, payload: dict[str, Any], error: type[Exception]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    with pytest.raises(error) as info:
        await provider(handler, fallback_models=[]).classify("text")
    assert KEY not in str(info.value)
    if status == 429:
        assert isinstance(info.value, AIBudgetExhausted) and info.value.daily_limit == 1000


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"promptFeedback": {"blockReason": "SAFETY"}}, AIBlocked),
        ({"candidates": []}, AIBlocked),
        (
            {"candidates": [{"content": {"parts": [{"text": "{"}]}, "finishReason": "MAX_TOKENS"}]},
            AIBlocked,
        ),
        (
            {
                "candidates": [
                    {"content": {"parts": [{"text": "not json"}]}, "finishReason": "STOP"}
                ]
            },
            AIFailed,
        ),
        (
            {
                "candidates": [
                    {
                        "content": {"parts": [{"text": '{"verification": "maybe"}'}]},
                        "finishReason": "STOP",
                    }
                ]
            },
            AIFailed,
        ),
    ],
)
async def test_gemini_bad_answers(answer: dict[str, Any], error: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer)

    with pytest.raises(error):
        await provider(handler).verify("text")


async def test_gemini_timeout_is_a_retryable_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(AIFailed, match="timeout"):
        await provider(handler).classify("text")


def test_json_schema_is_self_contained() -> None:
    schema = json_schema(ClassifyOutput)
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text and '"title"' not in text
    assert "release_from_custody" in text  # the enum is inlined


# ------------------------------------------------------------------ AIService: budget, pace, switch


async def test_daily_budget_stops_calls(sqlite_db: Database) -> None:
    clock = FakeClock()
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(max_calls_per_day=2), sqlite_db, clock, sleep=no_sleep)
    await service.run("classify", None, lambda: fake.classify("a"))
    await service.run("classify", None, lambda: fake.classify("b"))
    assert await service.usable() == "budget"
    with pytest.raises(AIBudgetExhausted):
        await service.run("classify", None, lambda: fake.classify("c"))
    assert len(fake.calls) == 2  # the third never reached the provider


async def test_budget_counts_from_the_quota_day_start(sqlite_db: Database) -> None:
    # 07:30 UTC on 21 Dec is 23:30 on 20 Dec in Los Angeles: the quota day began 20 Dec 08:00 UTC
    now = datetime(2026, 12, 21, 7, 30, tzinfo=UTC)
    assert quota_day_start(now, "America/Los_Angeles") == datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
    clock = FakeClock(now)
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(max_calls_per_day=1), sqlite_db, clock, sleep=no_sleep)
    await service.run("classify", None, lambda: fake.classify("a"))
    clock.advance(31 * 60)  # 08:01 UTC: a new quota day in Los Angeles
    await service.run("classify", None, lambda: fake.classify("b"))
    assert len(fake.calls) == 2


async def test_pace_waits_when_the_minute_is_full(sqlite_db: Database) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    fake = FakeAIProvider()
    service = AIService(
        fake,
        AIConfig(requests_per_minute=2),
        sqlite_db,
        FakeClock(),
        sleep=sleep,
        jitter=lambda: 0.0,
    )
    for text in ("a", "b", "c"):
        await service.run("classify", None, lambda t=text: fake.classify(t))  # type: ignore[misc]
    assert waits == [30.0]  # the third call waited for the minute's pace


async def test_admin_switch_stops_every_call(sqlite_db: Database) -> None:
    clock = FakeClock()
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(), sqlite_db, clock, sleep=no_sleep)
    async with sqlite_db.tx() as repos:
        await repos.settings.set(AI_ENABLED_KEY, False, clock.now())
    assert await service.usable() == "off"
    with pytest.raises(AIUnavailable, match="switched off"):
        await service.run("classify", None, lambda: fake.classify("a"))
    assert fake.calls == []


async def test_blocked_answer_is_not_retried_and_article_id_is_recorded(
    sqlite_db: Database,
) -> None:
    import uuid

    from wanger_rapnews.storage.models import Article

    fake = FakeAIProvider(errors={"summarize": AIBlocked("gemini blocked the prompt: SAFETY")})
    service = AIService(fake, AIConfig(max_attempts=3), sqlite_db, FakeClock(), sleep=no_sleep)
    article_id = uuid.uuid4()
    now = FakeClock().now()
    async with sqlite_db.tx() as repos:
        repos.session.add(
            Article(
                id=article_id,
                origin="manual",
                url="https://r.example/a",
                url_key="k" * 64,
                title="t",
                tags=[],
                status="received",
                fetched_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    with pytest.raises(AIBlocked):
        await service.run(
            "summarize", None, lambda: fake.summarize("x", max_chars=100), article_id=article_id
        )
    async with sqlite_db.tx() as repos:
        runs = list(await repos.session.scalars(sa.select(AIRun)))
    assert [(r.status, r.article_id) for r in runs] == [("blocked", article_id)]


async def test_meta_collects_successful_calls(sqlite_db: Database) -> None:
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    meta: list[Any] = []
    await service.run("verify", None, lambda: fake.verify("x"), meta=meta)
    assert [(op, call.model) for op, call in meta] == [("verify", "fake-1")]


# ------------------------------------------------------------------ transform for articles


async def test_article_summary_is_short_direct_and_uses_glossary_and_cap(
    sqlite_db: Database, cfg: AppConfig
) -> None:
    fake = FakeAIProvider(outputs={"verify": VerifyOutput(verification=Verification.OFFICIAL)})
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    text = "Persian rapper Hichkas released a new album in Tehran. " * 20
    classification = Classifier(cfg.classification).classify(text)
    pre = ClassifyOutput(categories=[], is_rap_news=True, importance=70, confidence=80)
    result = await Transformer(service, AIConfig()).run(
        post_id=None, mode=Mode.SMART, text=text, classification=classification,
        glossary="- Album → آلبوم", source="medium", cap=cap_for(Reliability.MEDIUM),
        precomputed=pre, summary_only=300,
    )  # fmt: skip
    names = [name for name, _ in fake.calls]
    assert names == ["summarize", "verify"]  # no translation step, classify reused
    assert fake.kwargs[0] == (
        "summarize",
        {"glossary": "- Album → آلبوم", "max_chars": 300, "language": "fa"},
    )
    assert ("verify", {"source": "medium"}) in fake.kwargs
    assert result.mode_used is Mode.SUMMARIZE
    assert result.verification is Verification.REPORTED  # OFFICIAL capped for a medium source
    assert result.scores == {"importance": 70, "confidence": 80}
    assert [op for op, _ in result.calls] == ["summarize", "verify"]


async def test_budget_and_block_reasons(sqlite_db: Database, cfg: AppConfig) -> None:
    text = "آلبوم جدید منتشر شد"
    classification = Classifier(cfg.classification).classify(text)
    for error, reason in (
        (AIBudgetExhausted("quota"), AI_BUDGET),
        (AIBlocked("SAFETY"), AI_BLOCKED),
    ):
        fake = FakeAIProvider(errors={"rewrite": error})
        service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
        result = await Transformer(service, AIConfig()).run(
            post_id=None, mode=Mode.REWRITE, text=text, classification=classification
        )
        assert result.review_reasons == [reason] and result.text is None


# ------------------------------------------------------------------ reliability cap (D-20)


@pytest.mark.parametrize(
    ("reliability", "verdict", "expected"),
    [
        (Reliability.OFFICIAL, Verification.OFFICIAL, Verification.OFFICIAL),
        (Reliability.OFFICIAL, Verification.CONFIRMED, Verification.REPORTED),  # one source
        (Reliability.HIGH, Verification.OFFICIAL, Verification.REPORTED),
        (Reliability.MEDIUM, Verification.REPORTED, Verification.REPORTED),
        (Reliability.LOW, Verification.REPORTED, Verification.UNVERIFIED),
        (Reliability.LOW, Verification.RUMOR, Verification.RUMOR),
        (Reliability.OFFICIAL, None, Verification.UNVERIFIED),
    ],
)
def test_reliability_caps_the_status(
    reliability: Reliability, verdict: Verification | None, expected: Verification
) -> None:
    assert decide(Classification(), verdict, cap=cap_for(reliability)) is expected


def test_phase_1_default_cap_is_unchanged() -> None:
    plain, hedge = Classification(), Classification(hedge=["گفته"])
    assert decide(plain, Verification.OFFICIAL) is Verification.REPORTED
    assert decide(plain, Verification.CONFIRMED) is Verification.REPORTED
    assert decide(hedge, Verification.OFFICIAL, cap=Verification.OFFICIAL) is Verification.REPORTED


# ------------------------------------------------------------------ relevance (D-19)


def with_artists(cfg: AppConfig, code: str, artists: list[str]) -> LanguagesConfig:
    packs = dict(cfg.languages.languages)
    packs[code] = packs[code].model_copy(update={"artists": artists})
    return cfg.languages.model_copy(update={"languages": packs})


@pytest.fixture
def relevance(cfg: AppConfig) -> RelevanceFilter:
    languages = with_artists(cfg, "fa", ["Hichkas", "هیچکس"])
    return RelevanceFilter(cfg.classification, RelevanceConfig(), languages)


@pytest.mark.parametrize(
    ("text", "language", "verdict", "final", "reason"),
    [
        ("Persian rapper drops a mixtape in Tehran", "en", "relevant", False, "topic_and_context"),
        ("آلبوم تازهٔ یک رپر منتشر شد", "fa", "relevant", False, "topic_and_context"),
        ("Drake drops a new album", "en", "irrelevant", True, "no_signal"),
        ("Kendrick Lamar rapper tour dates", "en", "irrelevant", False, "topic_only"),
        ("Iran's football team wins", "en", "irrelevant", False, "context_only"),
        ("Hichkas announces a show", "en", "relevant", False, "topic_and_context"),
        ("کنسرت پاپ در تهران", "fa", "irrelevant", False, "context_only"),
    ],
)
def test_relevance_rules(
    relevance: RelevanceFilter, text: str, language: str, verdict: str, final: bool, reason: str
) -> None:
    result = relevance.rules(text, language, SourceScope.MIXED)
    assert (result.verdict, result.final, result.reason) == (verdict, final, reason)


def test_relevance_dedicated_ai_and_no_ai(relevance: RelevanceFilter, cfg: AppConfig) -> None:
    assert relevance.rules("anything at all", "en", SourceScope.DEDICATED).final
    unsure = relevance.rules("Kendrick Lamar rapper tour", "en", SourceScope.MIXED)
    assert relevance.with_ai(unsure, True, 90).verdict == "relevant"
    assert relevance.with_ai(unsure, True, 40).verdict == "irrelevant"  # below ai_min_confidence
    assert relevance.with_ai(unsure, False, 99).verdict == "irrelevant"
    assert relevance.without_ai(unsure).verdict == "irrelevant"  # unsure_without_ai: ignore
    both = relevance.rules("Persian rapper in Tehran", "en", SourceScope.MIXED)
    assert relevance.without_ai(both).verdict == "relevant"
    review = RelevanceFilter(cfg.classification, RelevanceConfig(unsure_without_ai="review"))
    assert review.without_ai(review.rules("Iran news", "en", SourceScope.MIXED)).verdict == "review"


def test_ambiguous_words_are_not_topics(relevance: RelevanceFilter) -> None:
    # «بیت» (a poem's verse), «فلو», "freestyle" (wrestling!) are not rap signals on their own
    result = relevance.rules("قهرمانی کشتی آزاد ایران؛ یک بیت از حافظ", "fa", SourceScope.MIXED)
    assert result.signals.topic == []


# ------------------------------------------------------------------ terminology (D-23)


def test_glossary_finds_only_terms_in_the_text(cfg: AppConfig) -> None:
    glossary = Glossary([Entry(t.term, t.fa, t.note) for t in cfg.terminology.terms])
    found = {e.term for e in glossary.found("A new diss track and two singles; feat. on the EP")}
    assert {"Diss Track", "Diss", "Single", "EP"} <= found
    assert "Cypher" not in found
    assert glossary.for_text("nothing relevant here") == ""
    assert "دیس‌ترک" in glossary.for_text("diss track")


@pytest.mark.parametrize(
    "raw", ["no equals sign", "= فقط فارسی", "Term =", "A" * 101 + " = ب", "Bad <b> = ب"]
)
def test_parse_term_rejects(raw: str) -> None:
    with pytest.raises(TermError):
        parse_term(raw)


async def test_admin_terms_override_and_switch_off(sqlite_db: Database, cfg: AppConfig) -> None:
    service = TerminologyService(sqlite_db, cfg.terminology, FakeClock())
    base = {e.term: e for e in await service.entries()}
    assert base["Feature"].fa.startswith("فیت")
    await service.add("Feature = همکاری | ترجیح کانال", by=1)
    await service.add("Remix = ریمیکس", by=1)
    entries = {e.term: e for e in await service.entries()}
    assert entries["Feature"].fa == "همکاری" and entries["Feature"].origin == "admin"
    assert entries["Remix"].fa == "ریمیکس"
    assert await service.remove("diss track", by=1)  # case-insensitive
    assert "Diss Track" not in {e.term for e in await service.entries()}
    assert not await service.remove("Unknown Term", by=1)
    assert TerminologyConfig().terms == []


# ------------------------------------------------------------------ post-check of translations


@pytest.mark.parametrize(
    ("source", "output", "problems"),
    [
        ("Out on June 12.", "۱۲ ژوئن منتشر می‌شود.", []),
        ("Dec. 21, 2026 show", "کنسرت ۲۱ دسامبر ۲۰۲۶", []),
        ("2.5 million streams", "۲٫۵ میلیون استریم", []),
        ("12,000 tickets", "۱۲ هزار بلیت", []),
        ("Released in June.", "در تیر منتشر شد.", ["date:تیر"]),  # a converted calendar is computed
        ("Released in June.", "در ژوئیه منتشر شد.", ["date:ژوئیه"]),
        ("آلبوم منتشر شد", "آلبوم در آبان منتشر شد", ["date:آبان"]),  # Phase 1 missed «آ…» months
        ("آلبوم در آبان منتشر شد", "در آبان منتشر شد", []),
        ("12 tracks", "۱۳ ترک", ["number:13"]),
    ],
)
def test_postcheck_translations(source: str, output: str, problems: list[str]) -> None:
    assert postcheck(source, output).problems == problems


# ------------------------------------------------------------------ D-54: the AI's look at a post


async def test_which_posts_the_ai_looks_at(sqlite_db: Database) -> None:
    service = AIService(FakeAIProvider(), AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    default = Transformer(service, AIConfig())  # ai.sensitive_check: non_persian
    assert default.needs_sensitive_check("ru", "Новый трек") is True
    assert default.needs_sensitive_check(None, "Новый трек") is True  # not known as Persian
    assert default.needs_sensitive_check("fa", "آلبوم تازه") is False  # the keyword lists
    assert default.needs_sensitive_check("ru", "  ") is False  # nothing to look at
    always = Transformer(service, AIConfig(sensitive_check="always"))
    assert always.needs_sensitive_check("fa", "آلبوم تازه") is True
    off = Transformer(service, AIConfig(sensitive_check="off"))
    assert off.needs_sensitive_check("ru", "Новый трек") is False
    none = AIService(NoAIProvider(), AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    assert Transformer(none, AIConfig()).needs_sensitive_check("ru", "Новый трек") is False


async def test_the_ais_look_says_sensitive_or_not(sqlite_db: Database) -> None:
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    transformer = Transformer(service, AIConfig())
    assert await transformer.sensitive_check(post_id=None, text="Новый трек") == (
        [],
        {"sensitive": False, "topics": [], "reason": ""},
    )
    fake.outputs["detect_sensitive_content"] = SensitiveOutput(
        sensitive=True, topics=["a" * 60] * 9, reason="r" * 300
    )
    reasons, info = await transformer.sensitive_check(post_id=None, text="Новый трек")
    assert reasons == [SENSITIVE_AI]
    assert info["topics"] == ["a" * 40] * 5 and len(info["reason"]) == 200  # bounded record
    async with sqlite_db.tx() as repos:
        runs = (await repos.session.scalars(sa.select(AIRun))).all()
    assert [r.operation for r in runs] == ["detect_sensitive_content"] * 2  # audited (D-24)


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (AIFailed("bad answer"), "failed"),
        (AIBlocked("safety"), "blocked"),
        (AIUnavailable("down"), "unavailable"),
    ],
)
async def test_an_unanswered_look_is_a_human_look(
    sqlite_db: Database, error: Exception, why: str
) -> None:
    fake = FakeAIProvider(errors={"detect_sensitive_content": error})
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    reasons, info = await Transformer(service, AIConfig()).sensitive_check(
        post_id=None, text="Новый трек"
    )
    assert reasons == [SENSITIVE_UNCHECKED] and info == {"unchecked": why}


async def test_no_budget_left_is_a_human_look(sqlite_db: Database) -> None:
    fake = FakeAIProvider()
    cfg = AIConfig(max_calls_per_day=0)
    service = AIService(fake, cfg, sqlite_db, FakeClock(), sleep=no_sleep)
    reasons, info = await Transformer(service, cfg).sensitive_check(post_id=None, text="Трек")
    assert reasons == [SENSITIVE_UNCHECKED] and info == {"unchecked": "budget"}
    assert fake.calls == []
