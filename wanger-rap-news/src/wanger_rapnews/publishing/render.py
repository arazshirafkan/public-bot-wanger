"""Destination text from the Jinja2 templates (spec §5). The environment is sandboxed and
autoescaped: a channel title, CTA or AI text can never inject HTML or reach Python objects.

Phase 2 (docs/DECISIONS.md D-26): one set of templates per destination language —
``<kind>.<code>.html.j2``, and ``templates`` in pipeline.yaml for the default language. Every
method takes the channel's ``language`` (None: the default language)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from jinja2 import FileSystemLoader, StrictUndefined, Template, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from wanger_rapnews.config.models import LanguagesConfig, TemplatesConfig
from wanger_rapnews.core.telegram_html import esc, safe_href
from wanger_rapnews.publishing.fit import visible_len


class TemplateError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Attribution:
    source_username: str | None
    source_title: str
    source_url: str | None
    cta_text: str
    destination_username: str | None


#: the templates of a language (Phase 5: the daily brief)
KINDS = ("post", "attribution", "article", "article_attribution", "daily")


def template_names(cfg: TemplatesConfig, languages: LanguagesConfig, code: str) -> dict[str, str]:
    if code == languages.default:
        return {kind: str(getattr(cfg, kind)) for kind in KINDS}
    return {kind: f"{kind}.{code}.html.j2" for kind in KINDS}


@dataclass(frozen=True, slots=True)
class _Set:
    post: Template
    attribution: Template
    article: Template
    article_attribution: Template
    daily: Template


class Renderer:
    def __init__(
        self, templates_dir: Path, cfg: TemplatesConfig, languages: LanguagesConfig | None = None
    ) -> None:
        self._cfg = cfg
        self._languages = languages or LanguagesConfig()
        self._env = SandboxedEnvironment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(default=True, default_for_string=True),
            undefined=StrictUndefined,
            keep_trailing_newline=False,
        )
        self._sets: dict[str, _Set] = {}
        for code in self._languages.codes:
            names = template_names(cfg, self._languages, code)
            try:
                self._sets[code] = _Set(**{k: self._env.get_template(n) for k, n in names.items()})
            except Exception as exc:
                raise TemplateError(
                    f"cannot load the {code!r} templates from {templates_dir}: {exc}"
                ) from exc
        default = self._sets[self._languages.default]
        #: Phase 1 names (the default language)
        self._post = default.post
        self._attribution = default.attribution
        self._article = default.article
        self._article_attribution = default.article_attribution

    def _set(self, language: str | None) -> _Set:
        return self._sets[self._languages.code(language)]

    def body(
        self,
        *,
        body_html: str,
        headline: str | None = None,
        status_label: str | None = None,
        correction: bool = False,
        language: str | None = None,
        breaking: bool = False,
    ) -> str:
        return (
            self._set(language)
            .post.render(
                body=Markup(body_html),  # noqa: S704 — built by entities_to_html / esc(), escaped
                headline=headline,
                status_label=status_label,
                correction=correction,
                breaking=breaking,
            )
            .strip()
        )

    def daily(
        self,
        *,
        title: str,
        date: str,
        lines: list[DailyLine],
        cta_text: str,
        destination_username: str | None,
        language: str | None = None,
    ) -> str:
        """Phase 5 (D-44): the daily brief «🎤 Wanger Persian Rap Daily». It links only to
        the channel's own messages."""
        for line in lines:
            if line.url is not None and not line.url.startswith("https://t.me/"):
                raise TemplateError("a daily brief links only to the channel's own messages")
        return (
            self._set(language)
            .daily.render(
                title=title,
                date=date,
                lines=lines,
                cta_text=cta_text,
                destination_username=destination_username,
            )
            .strip()
        )

    def footer(self, attribution: Attribution, language: str | None = None) -> str:
        text = (
            self._set(language)
            .attribution.render(
                source_username=attribution.source_username,
                source_title=attribution.source_title[:64],
                source_url=attribution.source_url,
                cta_text=attribution.cta_text,
                destination_username=attribution.destination_username,
            )
            .strip()
        )
        if visible_len(text) > self._cfg.attribution_max_chars:
            raise TemplateError("the attribution block is longer than attribution_max_chars")
        return text

    # ---------------------------------------------------------------- Phase 2: articles
    def article_body(
        self,
        *,
        headline: str,
        summary: str | None,
        excerpt: str | None,
        status_label: str | None,
        correction: bool = False,
        language: str | None = None,
        breaking: bool = False,
    ) -> str:
        """A public-source item: every value is plain text (escaped by the template)."""
        return (
            self._set(language)
            .article.render(
                headline=headline,
                summary=summary,
                excerpt=excerpt,
                status_label=status_label,
                correction=correction,
                breaking=breaking,
            )
            .strip()
        )

    def article_footer(
        self,
        *,
        site_name: str,
        url: str,
        cta_text: str,
        destination_username: str | None,
        language: str | None = None,
    ) -> str:
        """The attribution of an article: never without its http(s) link (golden rule 4)."""
        href = safe_href(url)
        if href is None or not href.lower().startswith(("http://", "https://")):
            raise TemplateError("an article's link must be an http(s) URL")
        text = (
            self._set(language)
            .article_attribution.render(
                site_name=site_name[:64],
                url=href,
                cta_text=cta_text,
                destination_username=destination_username,
            )
            .strip()
        )
        if visible_len(text) > self._cfg.attribution_max_chars:
            raise TemplateError("the attribution block is longer than attribution_max_chars")
        return text


@dataclass(frozen=True, slots=True)
class DailyLine:
    """One news of the daily brief (plain text; the template escapes it)."""

    n: str
    headline: str
    url: str | None
    status: str
    source: str


def plain_to_html(text: str) -> str:
    """AI text is plain: escape it (never trusted as HTML)."""
    return esc(text)
