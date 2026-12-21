"""Destination text from the Jinja2 templates (spec §5). The environment is sandboxed and
autoescaped: a channel title, CTA or AI text can never inject HTML or reach Python objects."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from jinja2 import FileSystemLoader, StrictUndefined, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from wanger_rapnews.config.models import TemplatesConfig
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


class Renderer:
    def __init__(self, templates_dir: Path, cfg: TemplatesConfig) -> None:
        self._cfg = cfg
        self._env = SandboxedEnvironment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(default=True, default_for_string=True),
            undefined=StrictUndefined,
            keep_trailing_newline=False,
        )
        try:
            self._post = self._env.get_template(cfg.post)
            self._attribution = self._env.get_template(cfg.attribution)
            self._article = self._env.get_template(cfg.article)
            self._article_attribution = self._env.get_template(cfg.article_attribution)
        except Exception as exc:
            raise TemplateError(f"cannot load templates from {templates_dir}: {exc}") from exc

    def body(
        self,
        *,
        body_html: str,
        headline: str | None = None,
        status_label: str | None = None,
        correction: bool = False,
    ) -> str:
        return self._post.render(
            body=Markup(body_html),  # noqa: S704 — built by entities_to_html / esc(), escaped
            headline=headline,
            status_label=status_label,
            correction=correction,
        ).strip()

    def footer(self, attribution: Attribution) -> str:
        text = self._attribution.render(
            source_username=attribution.source_username,
            source_title=attribution.source_title[:64],
            source_url=attribution.source_url,
            cta_text=attribution.cta_text,
            destination_username=attribution.destination_username,
        ).strip()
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
    ) -> str:
        """A public-source item: every value is plain text (escaped by the template)."""
        return self._article.render(
            headline=headline,
            summary=summary,
            excerpt=excerpt,
            status_label=status_label,
            correction=correction,
        ).strip()

    def article_footer(
        self, *, site_name: str, url: str, cta_text: str, destination_username: str | None
    ) -> str:
        """The attribution of an article: never without its http(s) link (golden rule 4)."""
        href = safe_href(url)
        if href is None or not href.lower().startswith(("http://", "https://")):
            raise TemplateError("an article's link must be an http(s) URL")
        text = self._article_attribution.render(
            site_name=site_name[:64],
            url=href,
            cta_text=cta_text,
            destination_username=destination_username,
        ).strip()
        if visible_len(text) > self._cfg.attribution_max_chars:
            raise TemplateError("the attribution block is longer than attribution_max_chars")
        return text


def plain_to_html(text: str) -> str:
    """AI text is plain: escape it (never trusted as HTML)."""
    return esc(text)
