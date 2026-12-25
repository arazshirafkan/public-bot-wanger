"""Phase 2, docs/DECISIONS.md D-26 — the pure parts of the language channels: the language packs,
the Cyrillic-aware detector, ё = е, the post-check of Russian text (months, numbers, the quote
mark), the relevance filter per scene, the Russian templates, the prompts in the channel's
language and the transformer writing in it. No network, no real AI."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from tests.conftest import ROOT
from tests.fakes import FakeClock, no_sleep
from wanger_rapnews.ai.fake import FakeAIProvider
from wanger_rapnews.ai.gemini import GeminiProvider
from wanger_rapnews.ai.postcheck import postcheck
from wanger_rapnews.ai.prompts import PromptBook
from wanger_rapnews.ai.provider import SummaryOutput
from wanger_rapnews.ai.service import AIService
from wanger_rapnews.ai.terminology import Entry, Glossary
from wanger_rapnews.bot.keyboards import cycle_source
from wanger_rapnews.channel_settings import (
    DestinationConfig,
    SettingError,
    SourceSettings,
    parse_language,
)
from wanger_rapnews.config.models import (
    AIConfig,
    AppConfig,
    DestinationDefaults,
    LanguagePack,
    LanguagesConfig,
    LanguageTerm,
    RelevanceConfig,
    SourceDefaults,
    TerminologyConfig,
)
from wanger_rapnews.enums import Mode, Reliability, SourceScope, Verification
from wanger_rapnews.processing.classify import Classifier
from wanger_rapnews.processing.language import detect_language
from wanger_rapnews.processing.normalize import normalize
from wanger_rapnews.processing.relevance import RelevanceFilter
from wanger_rapnews.processing.transform import Transformer
from wanger_rapnews.publishing.compose import status_label
from wanger_rapnews.publishing.render import Attribution, Renderer
from wanger_rapnews.storage.db import Database

RU_MARK = ("перевод оригинальной цитаты",)

# ------------------------------------------------------------------ the language packs


def test_the_shipped_packs_are_persian_and_russian(cfg: AppConfig) -> None:
    languages = cfg.languages
    assert languages.codes == ["fa", "ru"] and languages.default == "fa"
    assert languages.code("ru") == "ru"
    assert languages.code("en") == "fa" and languages.code(None) == "fa"  # unknown → default
    assert languages.describe("ru") == "روسی (ru)"
    ru = languages.pack("ru")
    assert ru.status[Verification.UNVERIFIED] == "Не подтверждено"
    assert ru.quote_mark == "перевод оригинальной цитаты"
    assert "RUSSIAN rap" in ru.scene
    fa = languages.pack("fa")
    assert fa.status[Verification.RUMOR] == Verification.RUMOR.label_fa
    assert fa.quote_mark == "ترجمهٔ نقل‌قول اصلی"  # golden rule 3, unchanged


def test_a_pack_needs_every_status_label_and_valid_codes(cfg: AppConfig) -> None:
    ru = cfg.languages.pack("ru").model_dump()
    ru["status"].pop("rumor")
    with pytest.raises(ValidationError):
        LanguagePack.model_validate(ru)
    packs = {"fa": cfg.languages.pack("fa")}
    with pytest.raises(ValidationError):
        LanguagesConfig(default="ru", languages=packs)  # the default must be a pack
    with pytest.raises(ValidationError):
        LanguagesConfig(languages={**packs, "Russian": cfg.languages.pack("ru")})


def test_language_settings_accept_only_configured_languages(cfg: AppConfig) -> None:
    codes = cfg.languages.codes
    assert parse_language(" RU ", codes) == "ru"
    with pytest.raises(SettingError, match="fa, ru"):
        parse_language("de", codes)
    source = SourceSettings.defaults(SourceDefaults())
    assert source.scene == "fa" and source.reliability is Reliability.MEDIUM
    assert source.with_value("scene", "ru", languages=codes).scene == "ru"
    assert source.with_value("reliability", "low").reliability is Reliability.LOW
    with pytest.raises(SettingError):
        source.with_value("scene", "en", languages=codes)  # no English channel pack
    destination = DestinationConfig.defaults(DestinationDefaults())
    assert destination.with_value("language", "ru", languages=codes).default_language == "ru"
    assert cycle_source(source, "scene", codes) == ("scene", "ru")
    assert cycle_source(source.with_value("scene", "ru", languages=codes), "scene", codes) == (
        "scene",
        "fa",
    )
    assert cycle_source(source, "reliability", codes) == ("reliability", "low")


# ------------------------------------------------------------------ detecting a language


@pytest.mark.parametrize(
    ("text", "language"),
    [
        ("Новый трек Kanye West и Travis Scott", "ru"),
        ("Скриптонит выпустил альбом", "ru"),
        ("Kanye West drops a new track called Москва", "en"),
        ("Big Baby Tape & Kizaru – Bandana", "en"),
        ("Київ і Львів зустрічають", "uk"),
        ("رپر ایرانی آلبوم تازه‌اش را منتشر کرد", "fa"),
        ("", None),
    ],
)
def test_detect_language(text: str, language: str | None) -> None:
    assert detect_language(text) == language


def test_yo_is_e_in_matching() -> None:
    assert normalize("Ёлка и её трек") == normalize("Елка и ее трек")


# ------------------------------------------------------------------ the post-check in Russian


@pytest.mark.parametrize(
    ("source", "output", "source_language", "problems"),
    [
        ("The album got 2.5 million streams on Spotify in June.",
         "Альбом набрал 2,5 млн прослушиваний на Spotify в июне.", "en", []),
        ("12,000 fans came to the show.", "На концерт пришли 12 тысяч фанатов.", "en", []),
        ("12,000 fans came to the show.", "На концерт пришли 12 000 фанатов.", "en", []),
        ("12,000 fans came to the show.", "На концерт пришли 15 000 фанатов.", "en",
         ["number:15000"]),
        ("Концерт прошёл 15 июня.", "Концерт прошел 15 июня.", "ru", []),
        ("Концерт прошёл в Москве.", "Концерт прошел в мае в Москве.", "ru", ["date:мае"]),
        ("Скриптонит собрал 2,5 млн просмотров", "Скриптонит собрал 25 млн просмотров", "ru",
         ["number:25"]),
    ],
)  # fmt: skip
def test_postcheck_reads_russian_numbers_and_months(
    source: str, output: str, source_language: str, problems: list[str]
) -> None:
    check = postcheck(
        source, output, language="ru", source_language=source_language, quote_marks=RU_MARK
    )
    assert check.problems == problems


def test_postcheck_translated_quotes_need_the_channels_mark() -> None:
    source = 'He said "I am back".'
    marked = "Он сказал: «Я вернулся» (перевод оригинальной цитаты)."
    assert postcheck(source, marked, language="ru", quote_marks=RU_MARK).ok
    unmarked = "Он сказал: «Я вернулся»."
    assert postcheck(source, unmarked, language="ru", quote_marks=RU_MARK).problems == [
        "quote:Я вернулся"
    ]
    # the Persian mark does not count in the Russian channel
    persian = "Он сказал: «Я вернулся» (ترجمهٔ نقل‌قول اصلی)."
    assert not postcheck(source, persian, language="ru", quote_marks=RU_MARK).ok


def test_persian_postcheck_is_unchanged() -> None:
    assert postcheck("۱۲,۰۰۰ نفر آمدند", "۱۲ هزار نفر آمدند").ok
    assert postcheck("1,500 people", "1500 people").ok  # English: a thousands separator


# ------------------------------------------------------------------ relevance per scene


def test_relevance_follows_the_channels_scene(cfg: AppConfig) -> None:
    relevance = RelevanceFilter(cfg.classification, RelevanceConfig(), cfg.languages)
    mixed = SourceScope.MIXED
    russian = relevance.rules("Russian rapper Oxxxymiron plays Moscow", "en", mixed, "ru")
    assert (russian.verdict, russian.reason) == ("relevant", "topic_and_context")
    assert russian.signals.scene == "ru"
    # the same item is not Persian rap: only a topic word for the Persian channel
    persian = relevance.rules("Russian rapper Oxxxymiron plays Moscow", "en", mixed, "fa")
    assert persian.reason == "topic_only"
    # a Russian text is a Russian context by itself; a Persian one is not
    text = relevance.rules("Новый рэп-альбом вышел в пятницу", "ru", mixed, "ru")
    assert text.reason == "topic_and_context" and text.signals.scene_text
    assert relevance.rules("آلبوم تازهٔ یک رپر", "fa", mixed, "ru").reason == "topic_only"
    # Phase 1's call (no scene) is the Persian channel's
    assert relevance.rules("Persian rapper in Tehran", "en", mixed).reason == "topic_and_context"


def test_ambiguous_russian_words_are_not_topics(cfg: AppConfig) -> None:
    relevance = RelevanceFilter(cfg.classification, RelevanceConfig(), cfg.languages)
    result = relevance.rules("Баттл танцоров и фристайл на лыжах в Москве", "ru", "mixed", "ru")
    assert result.signals.topic == []


def test_russian_sensitive_words_are_found(cfg: AppConfig) -> None:
    classifier = Classifier(cfg.classification)
    assert classifier.classify("Рэпер задержан в Москве").sensitive
    assert classifier.classify("Умер известный рэпер").sensitive


# ------------------------------------------------------------------ templates


def test_russian_templates_and_labels(cfg: AppConfig) -> None:
    renderer = Renderer(ROOT / "templates", cfg.pipeline.templates, cfg.languages)
    ru = cfg.languages.pack("ru")
    body = renderer.body(
        body_html="Текст", headline="Заголовок", status_label=status_label("rumor", ru),
        correction=True, language="ru",
    )  # fmt: skip
    assert "⚠️ <b>Исправление</b>" in body and "📌 Статус: Слух" in body
    footer = renderer.footer(
        Attribution("src", "Src", "https://t.me/src/1", ru.cta_text or "", "rus"), language="ru"
    )
    assert "📰 Источник: @src" in footer and "🔗 Оригинал:" in footer
    assert "📢 Новости русского рэпа" in footer
    persian = renderer.body(body_html="متن", status_label=status_label("rumor"))
    assert f"📌 وضعیت: {Verification.RUMOR.label_fa}" in persian  # the default is unchanged


# ------------------------------------------------------------------ prompts and the transformer


def answer(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }


async def test_gemini_writes_in_the_channels_language(cfg: AppConfig) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["contents"][0]["parts"][0]["text"])
        if len(prompts) == 1:
            return httpx.Response(200, json=answer({"headline": "З", "summary": "С"}))
        return httpx.Response(
            200,
            json=answer(
                {"categories": [], "is_rap_news": True, "importance": 50, "confidence": 50}
            ),
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gemini = GeminiProvider(
        SecretStr("test-key-not-real"), http, AIConfig(), PromptBook.load(ROOT / "prompts"),
        cfg.languages,
    )  # fmt: skip
    await gemini.summarize("Oxxxymiron released an album.", max_chars=300, language="ru")
    await gemini.classify("Oxxxymiron released an album.", scene="ru")
    summary, classify = prompts
    assert "Russian (русский)" in summary and "«перевод оригинальной цитаты»" in summary
    assert "Persian" not in summary and "ترجمهٔ" not in summary
    assert "RUSSIAN rap" in classify and "{scene}" not in classify


async def test_smart_translates_into_the_channels_language(
    sqlite_db: Database, cfg: AppConfig
) -> None:
    fake = FakeAIProvider()
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    transformer = Transformer(service, AIConfig(), cfg.languages)
    classifier = Classifier(cfg.classification)
    english = "Oxxxymiron released a new album on Friday."
    await transformer.run(
        post_id=None, mode=Mode.SMART, text=english,
        classification=classifier.classify(english), language="ru",
    )  # fmt: skip
    translate = [kw for name, kw in fake.kwargs if name == "translate"]
    assert translate and translate[0]["target"] == "ru"
    written = [kw for name, kw in fake.kwargs if name in ("rewrite", "summarize")]
    assert written and all(kw["language"] == "ru" for kw in written)
    fake.kwargs.clear()
    russian = "Oxxxymiron выпустил новый альбом в пятницу."
    await transformer.run(
        post_id=None, mode=Mode.SMART, text=russian,
        classification=classifier.classify(russian), language="ru",
    )  # fmt: skip
    assert not [name for name, _ in fake.kwargs if name == "translate"]  # already Russian


async def test_a_russian_summary_without_invented_facts_passes(
    sqlite_db: Database, cfg: AppConfig
) -> None:
    source = "Oxxxymiron's album got 2.5 million streams on Spotify in June."
    fake = FakeAIProvider(
        outputs={
            "summarize": SummaryOutput(
                headline="Альбом Oxxxymiron",
                summary="Альбом Oxxxymiron набрал 2,5 млн прослушиваний на Spotify в июне.",
            )
        }
    )
    service = AIService(fake, AIConfig(), sqlite_db, FakeClock(), sleep=no_sleep)
    result = await Transformer(service, AIConfig(), cfg.languages).run(
        post_id=None, mode=Mode.SUMMARIZE, text=source,
        classification=Classifier(cfg.classification).classify(source), language="ru",
    )  # fmt: skip
    assert not [r for r in result.review_reasons if r.startswith("postcheck:")]


# ------------------------------------------------------------------ D-62: a dictionary per language
def test_a_persian_text_finds_another_languages_terms_through_the_persian_forms(
    cfg: AppConfig,
) -> None:
    russian = Glossary([Entry("Album", "альбом"), Entry("Diss Track", "дисс-трек", "ответ")])
    persian = Glossary([Entry(t.term, t.fa, t.note) for t in cfg.terminology.terms])
    text = "آلبوم تازهٔ یک رپر ایرانی و یک دیس‌ترک امروز منتشر شد"
    assert russian.found(text) == []  # no Russian form and no English term in it
    through = {entry.key for entry in persian.found(text)}
    rendered = russian.render(russian.found(text, through))
    assert rendered == "- Album → альбом\n- Diss Track → дисс-трек (ответ)"
    assert "آلبوم" not in rendered and "دیس" not in rendered  # never a Persian form
    assert russian.found("nothing here", through) != []  # ``through`` alone is enough
    assert russian.found("nothing here") == []


def test_a_dictionary_is_only_for_a_configured_language(cfg: AppConfig) -> None:
    def app(languages: dict[str, list[LanguageTerm]]) -> AppConfig:
        terms = TerminologyConfig(terms=cfg.terminology.terms, languages=languages)
        return AppConfig(
            pipeline=cfg.pipeline,
            classification=cfg.classification,
            terminology=terms,
            languages=cfg.languages,
        )

    feature = LanguageTerm(term="Feature", form="фит", note="یا «при участии»")
    assert app({"ru": [feature]}).terminology.languages["ru"][0].form == "фит"
    for wrong in ("xx", "fa"):  # unknown, and the Persian terms belong in ``terms``
        with pytest.raises(ValidationError):
            app({wrong: [feature]})
    with pytest.raises(ValidationError):  # a form, never a Persian ``fa`` field
        LanguageTerm.model_validate({"term": "Feature", "fa": "фит"})
    assert cfg.terminology.languages == {}  # the shipped file: the admins choose the forms
