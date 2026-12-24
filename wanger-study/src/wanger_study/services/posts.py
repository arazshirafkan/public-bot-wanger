"""What a post says: the article, its deadlines and its Persian text → the message."""

from __future__ import annotations

import hashlib
from datetime import datetime

from wanger_study.config.models import INTERNATIONAL, AppConfig
from wanger_study.core.text import truncate
from wanger_study.core.urls import clean_link
from wanger_study.db.repositories import Repositories
from wanger_study.db.tables import Article, Summary
from wanger_study.domain.deadlines import DeadlineReader, DeadlineSet
from wanger_study.domain.draft import Draft
from wanger_study.domain.enums import ReplyKind
from wanger_study.domain.facts import FactReader, Facts
from wanger_study.domain.normalize import url_policy
from wanger_study.domain.opportunities import Relation
from wanger_study.formatting.post import (
    NOTE_CONFIRMED,
    NOTE_UPDATE,
    STATUS_CONFIRMED,
    STATUS_EARLY,
    STATUS_OFFICIAL,
    CorrectionContent,
    PostContent,
    render_correction,
    render_post,
    short_summary,
)
from wanger_study.services.opportunities import OpportunityService, is_correction

STATUSES = {
    "status_official": STATUS_OFFICIAL,
    "status_confirmed": STATUS_CONFIRMED,
    "status_early": STATUS_EARLY,
}
NOTES = {ReplyKind.CONFIRMED.value: NOTE_CONFIRMED, ReplyKind.UPDATE.value: NOTE_UPDATE}


def source_text(article: Article, limit: int) -> str:
    """What the AI reads and the guard compares with: headline and feed text."""
    body = article.content_original or article.description_original
    if article.description_original and article.description_original not in body:
        body = f"{article.description_original}\n\n{body}"
    return truncate(f"{article.title_original}\n\n{body}".strip(), limit)


def version_of(article: Article) -> str:
    """Another text, deadline or reason to wait is another version: the owner's tap counts only for
    the version on the card."""
    shown = f"{article.hash}|{article.deadline_key}|{article.status_reason}|{article.revision}"
    digest = hashlib.sha256(shown.encode()).hexdigest()[:8]
    return f"{article.summary_id or 0}-{digest}"


class PostBuilder:
    def __init__(self, config: AppConfig, opportunities: OpportunityService) -> None:
        self._cfg = config
        self._facts = FactReader(config.facts)
        self._reader = DeadlineReader(config.deadlines)
        self._opportunities = opportunities

    async def of(
        self, repos: Repositories, article: Article, now: datetime, *, plain: bool = False
    ) -> str:
        """The message exactly as it would be sent now. ``plain``: the whole item by itself, for
        someone who does not see the post it answers."""
        deadlines = await repos.deadlines.current(article.id)
        summary = await repos.summaries.get(article.summary_id)
        status = await self.status(repos, article)
        if plain:
            return self._render(article, deadlines, summary, status, now, note=False)
        if is_correction(article):
            return await self._correction(repos, article, deadlines, summary, status, now)
        return self._render(article, deadlines, summary, status, now)

    async def status(self, repos: Repositories, article: Article) -> str:
        return STATUSES[await self.status_key(repos, article)]

    async def status_key(self, repos: Repositories, article: Article) -> str:
        """The key of the status in config/locales.yaml."""
        source = self._cfg.source(article.source_id)
        if source is not None and source.is_official:
            return "status_official"
        others = await self._opportunities.evidence(repos, article)
        if any(e.relation is Relation.DIFFERENT and e.source.is_official for e in others):
            return "status_early"
        return "status_confirmed" if any(e.confirms for e in others) else "status_early"

    async def _correction(
        self,
        repos: Repositories,
        article: Article,
        deadlines: DeadlineSet,
        summary: Summary | None,
        status: str,
        now: datetime,
    ) -> str:
        assert article.reply_to_id is not None
        earlier = await repos.articles.get(article.reply_to_id)
        post = await repos.posts.last_shown(article.reply_to_id)
        if post is not None and post.claimed_at is not None:
            before = await repos.deadlines.at(article.reply_to_id, post.claimed_at)
        else:
            before = await repos.deadlines.current(article.reply_to_id)
        summary = summary or await repos.summaries.get(earlier.summary_id if earlier else None)
        title = (
            Draft.model_validate(summary.draft).title.text if summary else article.title_original
        )
        if self._reader.mentions(title):  # the headline may still carry the old date
            category = self._cfg.categories.get(article.category)
            title = category.name_fa if category else ""
        correction = CorrectionContent(
            title=title,
            before=before,
            now=deadlines,
            status=status,
            source_name=self.source_name(article),
            url=self.link(article),
        )
        return render_correction(correction, now, self._cfg.pipeline.publish.message_limit)

    def _render(
        self,
        article: Article,
        deadlines: DeadlineSet,
        summary: Summary | None,
        status: str,
        now: datetime,
        *,
        note: bool = True,
    ) -> str:
        source = self._cfg.source(article.source_id)
        category = self._cfg.categories.get(article.category)
        found = self.facts(article)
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
            status=status,
            source_name=self.source_name(article),
            url=self.link(article),
            hashtags=list((article.classification or {}).get("hashtags") or []),
            quoted=summary is None,
            note=NOTES.get(article.reply_kind or "", "") if note else "",
        )
        return render_post(post, now, self._cfg.pipeline.publish.message_limit)

    def title(self, article: Article, summary: Summary | None) -> str:
        """The headline for lists and reminders. After a correction, one with a date in it may
        still carry the old date: the kind of news and the source stand in for it."""
        title = (
            Draft.model_validate(summary.draft).title.text if summary else article.title_original
        )
        if article.reply_kind == ReplyKind.DEADLINE.value and self._reader.mentions(title):
            category = self._cfg.categories.get(article.category)
            return f"{category.name_fa if category else ''} — {self.source_name(article)}"
        return title

    def original_title(self, article: Article) -> str | None:
        """For readers of another language; None: after a correction its date may be the old one."""
        title = article.title_original
        if article.reply_kind == ReplyKind.DEADLINE.value and self._reader.mentions(title):
            return None
        return title

    def facts(self, article: Article) -> Facts:
        """Funding and conditions in the source's own words."""
        parts = (article.description_original, article.content_original)
        return self._facts.read(article.title_original, "\n".join(p for p in parts if p))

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
