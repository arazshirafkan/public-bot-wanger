"""Destination text from the Jinja2 templates (spec §5). The environment is sandboxed and
autoescaped: a channel title, CTA or AI text can never inject HTML or reach Python objects."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from jinja2 import FileSystemLoader, StrictUndefined, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from wanger_rapnews.config.models import TemplatesConfig
from wanger_rapnews.core.telegram_html import esc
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


def plain_to_html(text: str) -> str:
    """AI text is plain: escape it (never trusted as HTML)."""
    return esc(text)
