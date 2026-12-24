"""What a post says: the article, its deadlines and its Persian text → the message."""

from __future__ import annotations

import hashlib
from datetime import datetime

from wanger_study.config.models import INTERNATIONAL, AppConfig
from wanger_study.core.text import truncate
from wanger_study.core.urls import clean_link
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, Summary
from wanger_study.domain.deadlines import DeadlineSet
from wanger_study.domain.draft import Draft
from wanger_study.domain.facts import FactReader, Facts
from wanger_study.domain.normalize import url_policy
from wanger_study.formatting.post import (
    STATUS_EARLY,
    STATUS_OFFICIAL,
    PostContent,
    render_post,
    short_summary,
)


def source_text(article: Article, limit: int) -> str:
    """What the AI reads and the guard compares with: headline and feed text."""
    body = article.content_original or article.description_original
    if article.description_original and article.description_original not in body:
        body = f"{article.description_original}\n\n{body}"
    return truncate(f"{article.title_original}\n\n{body}".strip(), limit)


def version_of(article: Article) -> str:
    """Another text or another deadline is another version: the owner's tap counts only for the
    version on the card."""
    digest = hashlib.sha256(f"{article.hash}|{article.deadline_key}".encode()).hexdigest()[:8]
    return f"{article.summary_id or 0}-{digest}"


class PostBuilder:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._facts = FactReader(config.facts)

    async def of(self, repos: Repositories, article: Article, now: datetime) -> str:
        deadlines = await repos.deadlines.current(article.id)
        summary = await repos.summaries.get(article.summary_id)
        return self.render(article, deadlines, summary, now)

    def render(
        self, article: Article, deadlines: DeadlineSet, summary: Summary | None, now: datetime
    ) -> str:
        source = self._cfg.source(article.source_id)
        category = self._cfg.categories.get(article.category)
        body = "\n".join(
            part for part in (article.description_original, article.content_original) if part
        )
        found = self._facts.read(article.title_original, body)
        if summary is not None:
            draft = Draft.model_validate(summary.draft)
            title, text, facts = draft.title.text, draft.summary_text, _persian(draft, found)
        else:
            quotable = source is not None and source.excerpt
            title, facts = article.title_original, found
            text = short_summary(article.description_original) if quotable else ""
        post = PostContent(
            icon=category.icon if category else "",
            title=title,
            countries=[self._country(c) for c in article.countries],
            levels=self._cfg.levels.names(article.levels),
            summary=text,
            opportunity=category is not None and category.opportunity,
            facts=facts,
            deadlines=deadlines,
            status=STATUS_OFFICIAL if source is not None and source.is_official else STATUS_EARLY,
            source_name=self.source_name(article),
            url=self.link(article),
            hashtags=list((article.classification or {}).get("hashtags") or []),
            quoted=summary is None,
        )
        return render_post(post, now, self._cfg.pipeline.publish.message_limit)

    def source_name(self, article: Article) -> str:
        source = self._cfg.source(article.source_id)
        return source.name if source else article.source_id

    def link(self, article: Article) -> str:
        return clean_link(article.url, url_policy(self._cfg.pipeline.dedup))

    def _country(self, country_id: str) -> str:
        if country_id == INTERNATIONAL:
            return "🌐 چند کشور"
        country = self._cfg.countries.get(country_id)
        return f"{country.flag} {country.name_fa}" if country else country_id


def _persian(draft: Draft, found: Facts) -> Facts:
    """The Persian funding and conditions. What the draft leaves out although the rules found it is
    "in the source, see the link", never "not stated"."""
    return Facts(
        funding=[draft.funding.text] if draft.funding else [],
        conditions=[c.text for c in draft.conditions],
        funding_long=bool(found.funding) or found.funding_long,
        conditions_long=bool(found.conditions) or found.conditions_long,
    )
