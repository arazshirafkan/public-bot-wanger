"""Translation: approved items → every active language, several languages per request.

One request holds up to ``ai.texts_per_call`` texts (items x languages), the most important items
first. Every translation is stored once per (base text, language, prompt version), then checked:
deterministically (domain/translation.py), then by one AI request for all of them. A rejected
translation closes only its own language; the others go on.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from wanger_gaming.ai.provider import AIError
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.db.tables import Article, BaseTextRow, Delivery, Translation
from wanger_gaming.domain import translation as checks
from wanger_gaming.domain.base_text import Certainty
from wanger_gaming.domain.enums import DeliveryStatus
from wanger_gaming.domain.names import LocalName, has_name
from wanger_gaming.services.budget import AICaller
from wanger_gaming.services.context import RunContext
from wanger_gaming.services.languages import Rules
from wanger_gaming.services.publish import settle

RETRY_AFTER = timedelta(minutes=10)
WINDOW = 400  # open rows looked at per round


@dataclass(slots=True)
class TranslateReport:
    translated: dict[str, int] = field(default_factory=dict)
    rejected: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"translated": dict(self.translated), "rejected": dict(self.rejected)}


@dataclass(slots=True)
class Work:
    """One text to make (or only to check)."""

    delivery: Delivery
    article: Article
    base: BaseTextRow
    stored: Translation | None = None

    @property
    def language(self) -> str:
        return self.delivery.language


def pack(work: Sequence[Work], texts_per_call: int) -> list[Work]:
    """The first request's texts. An item's languages stay together when they fit."""
    chosen: list[Work] = []
    ids = list(dict.fromkeys(w.article.id for w in work))
    for article_id in ids:
        group = [w for w in work if w.article.id == article_id]
        room = texts_per_call - len(chosen)
        if len(group) > room and chosen:
            break
        chosen += group[:room]
    return chosen


class TranslateStage:
    def __init__(self, config: AppConfig, rules: Rules) -> None:
        self._cfg = config
        self._ai = config.pipeline.ai
        self._rules = rules
        self._packs = config.languages.languages

    async def run(
        self,
        repos: Repositories,
        ctx: RunContext,
        caller: AICaller,
        languages: Sequence[str],
        report: TranslateReport,
    ) -> None:
        wanted = [code for code in languages if code != "en"]
        if not wanted:
            return
        local_names = [
            LocalName(row.name, tuple(row.aliases), row.language, row.local_name)
            for row in await repos.glossary.verified()
        ]
        while True:
            to_make, to_check = await self._open(repos, ctx, caller, wanted)
            if to_check:
                if not caller.fits(1):
                    return
                batch = pack(to_check, self._ai.texts_per_call)
                await self._ai_check(repos, ctx, caller, batch, local_names, report)
            elif to_make:
                if not caller.fits(2 if self._ai.verify_translations else 1):
                    return
                batch = pack(to_make, self._ai.texts_per_call)
                await self._translate(repos, ctx, caller, batch, local_names, report)
            else:
                return
            if caller.stopped:
                return

    async def _open(
        self, repos: Repositories, ctx: RunContext, caller: AICaller, languages: list[str]
    ) -> tuple[list[Work], list[Work]]:
        """(to translate, only to check). A stored translation is used, never made again."""
        version = caller.provider.prompt_version("translate")
        to_make: list[Work] = []
        to_check: list[Work] = []
        rows = await repos.deliveries.due(DeliveryStatus.TRANSLATE, languages, ctx.now(), WINDOW)
        for delivery, article in rows:
            base = await repos.texts.base(delivery.base_text_id)
            assert base is not None  # a foreign key
            stored = await repos.texts.translation(base.id, delivery.language, version)
            if stored is None and base.origin == "rules":  # made without the AI
                stored = await repos.texts.approved(base.id, delivery.language)
            if stored is None:
                to_make.append(Work(delivery, article, base))
            elif stored.status == "unchecked":
                to_check.append(Work(delivery, article, base, stored))
            else:
                await self._close(repos, ctx, delivery, article, stored)
        await repos.commit()
        return to_make, to_check

    async def _close(
        self,
        repos: Repositories,
        ctx: RunContext,
        delivery: Delivery,
        article: Article,
        stored: Translation,
    ) -> None:
        status = DeliveryStatus.READY if stored.status == "ok" else DeliveryStatus.REJECTED
        await repos.deliveries.set(delivery, status, ctx.now(), stored.reason)
        await settle(repos, article, ctx.now())  # it may have been the last open language

    # ---------------------------------------------------------------- translate
    @staticmethod
    def _by_item(batch: Iterable[Work]) -> dict[int, list[Work]]:
        groups: dict[int, list[Work]] = {}
        for work in batch:
            groups.setdefault(work.article.id, []).append(work)
        return groups

    @staticmethod
    def _local(names: Sequence[LocalName], works: list[Work]) -> dict[str, dict[str, str]]:
        """language → {official name: official local name}, for names in this text."""
        text = f"{works[0].base.title}\n{works[0].base.summary}"
        codes = {w.language for w in works}
        out: dict[str, dict[str, str]] = {}
        for entry in names:
            if entry.language in codes and any(has_name(s, text) for s in entry.spellings):
                out.setdefault(entry.language, {})[entry.name] = entry.local
        return out

    async def _translate(
        self,
        repos: Repositories,
        ctx: RunContext,
        caller: AICaller,
        batch: list[Work],
        local_names: list[LocalName],
        report: TranslateReport,
    ) -> None:
        items = [
            {
                "id": str(article_id),
                "status": works[0].article.certainty,
                "title": works[0].base.title,
                "summary": works[0].base.summary,
                "keep_names": works[0].base.names,
                "local_names": self._local(local_names, works),
                "languages": [w.language for w in works],
            }
            for article_id, works in self._by_item(batch).items()
        ]
        codes = sorted({w.language for w in batch})
        languages = [
            {"code": c, "name": self._packs[c].name, "notes": self._packs[c].notes} for c in codes
        ]
        result = await caller.call(
            repos,
            ctx,
            "translate",
            list(self._by_item(batch)),
            lambda: caller.provider.translate(items, languages=languages),
        )
        if isinstance(result, AIError):
            if not caller.stopped:
                await self._retry(repos, ctx, batch, f"no_answer: {result.status}", report)
            return
        answers = {(t.id, t.language): t for t in reversed(result.data.translations)}
        missing: list[Work] = []
        fresh: list[Work] = []
        for work in batch:
            answer = answers.get((str(work.article.id), work.language))
            if answer is None:
                missing.append(work)
                continue
            title, summary = " ".join(answer.title.split()), answer.summary.strip()
            reason = checks.check(
                checks.BaseText(
                    work.base.title,
                    work.base.summary,
                    Certainty(work.article.certainty or "report"),
                    tuple(work.base.names),
                ),
                title,
                summary,
                target=self._rules[work.language],
                english=self._rules["en"],
                cfg=self._cfg.pipeline.guard,
                local_names=local_names,
            )
            passed = "unchecked" if self._ai.verify_translations else "ok"
            work.stored = await repos.texts.add_translation(
                Translation(
                    base_text_id=work.base.id,
                    language=work.language,
                    prompt_version=result.usage.prompt_version,
                    model=result.usage.model,
                    title=title,
                    summary=summary,
                    status="rejected" if reason else passed,
                    reason=reason or None,
                    created_at=ctx.now(),
                )
            )
            if work.stored.status == "unchecked":
                fresh.append(work)
            else:
                await self._done(repos, ctx, work, work.stored, report)
        await self._retry(repos, ctx, missing, "no_answer", report)
        await repos.commit()
        if fresh and caller.stopped is None:
            await self._ai_check(repos, ctx, caller, fresh, local_names, report)

    # ---------------------------------------------------------------- the AI check
    async def _ai_check(
        self,
        repos: Repositories,
        ctx: RunContext,
        caller: AICaller,
        batch: list[Work],
        local_names: list[LocalName],
        report: TranslateReport,
    ) -> None:
        """One request for all. Without a verdict a text stays unchecked and is not published."""
        items = []
        for article_id, works in self._by_item(batch).items():
            texts = [
                {
                    "language": w.language,
                    "language_name": self._packs[w.language].name,
                    "title": w.stored.title,
                    "summary": w.stored.summary,
                }
                for w in works
                if w.stored is not None
            ]
            items.append(
                {
                    "id": str(article_id),
                    "status": works[0].article.certainty,
                    "english": {"title": works[0].base.title, "summary": works[0].base.summary},
                    "local_names": self._local(local_names, works),
                    "translations": texts,
                }
            )
        result = await caller.call(
            repos,
            ctx,
            "check",
            sorted({w.article.id for w in batch}),
            lambda: caller.provider.check(items),
        )
        if isinstance(result, AIError):
            if not caller.stopped:
                await self._retry(repos, ctx, batch, "ai_check: unavailable", report)
            return
        verdicts = {(c.id, c.language): c for c in result.data.checks}
        missing = []
        for work in batch:
            verdict = verdicts.get((str(work.article.id), work.language))
            if verdict is None or work.stored is None:
                missing.append(work)
                continue
            work.stored.status = "ok" if verdict.faithful else "rejected"
            work.stored.reason = (
                None if verdict.faithful else f"ai_check: {verdict.problem or 'not faithful'}"[:300]
            )
            await self._done(repos, ctx, work, work.stored, report)
        await self._retry(repos, ctx, missing, "ai_check: no verdict", report)
        await repos.commit()

    # ---------------------------------------------------------------- results
    async def _done(
        self,
        repos: Repositories,
        ctx: RunContext,
        work: Work,
        stored: Translation,
        report: TranslateReport,
    ) -> None:
        await self._close(repos, ctx, work.delivery, work.article, stored)
        counter = report.translated if stored.status == "ok" else report.rejected
        counter[work.language] = counter.get(work.language, 0) + 1
        if stored.status != "ok":
            await ctx.event(
                repos,
                "warning",
                "translation_rejected",
                article=work.article.id,
                language=work.language,
                reason=stored.reason,
            )

    async def _retry(
        self,
        repos: Repositories,
        ctx: RunContext,
        works: Sequence[Work],
        reason: str,
        report: TranslateReport,
    ) -> None:
        now = ctx.now()
        for work in works:
            work.delivery.attempts += 1
            if work.delivery.attempts >= self._ai.max_attempts:
                await repos.deliveries.set(work.delivery, DeliveryStatus.REJECTED, now, reason)
                await settle(repos, work.article, now)
                report.rejected[work.language] = report.rejected.get(work.language, 0) + 1
                await ctx.event(
                    repos,
                    "warning",
                    "translation_rejected",
                    article=work.article.id,
                    language=work.language,
                    reason=reason,
                )
            else:
                await repos.deliveries.set(
                    work.delivery,
                    DeliveryStatus.TRANSLATE,
                    now,
                    reason,
                    retry_at=now + RETRY_AFTER,
                )
        await repos.commit()
