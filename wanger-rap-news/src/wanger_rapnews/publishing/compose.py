"""A stored post + its channels → the HTML parts the planner needs (news part, attribution,
media, link preview). Shared by publishing, edits and corrections."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.channel_settings import DestinationConfig, SourceSettings
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc, safe_href
from wanger_rapnews.enums import Mode, Verification
from wanger_rapnews.ingestion.extract import MediaItem
from wanger_rapnews.publishing.entities import entities_to_html
from wanger_rapnews.publishing.planner import PlanInput
from wanger_rapnews.publishing.render import Attribution, Renderer, plain_to_html
from wanger_rapnews.sources.articles import site_of
from wanger_rapnews.storage.models import Article, Channel, TelegramPost
from wanger_rapnews.storage.repositories import Repos

_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PostContext:
    source: Channel | None
    source_settings: SourceSettings
    destination: Channel
    destination_settings: DestinationConfig


async def load_context(repos: Repos, post: TelegramPost, cfg: AppConfig) -> PostContext | None:
    """None when no destination is set."""
    destination = await repos.channels.active_destination()
    if destination is None:
        return None
    source = await repos.channels.by_chat_id(post.chat_id)
    source_row = await repos.channels.source_settings(source.id) if source else None
    dest_row = await repos.channels.destination_settings(destination.id)
    return PostContext(
        source=source,
        source_settings=SourceSettings.of(source_row, cfg.pipeline.defaults.source),
        destination=destination,
        destination_settings=DestinationConfig.of(dest_row, cfg.pipeline.defaults.destination),
    )


def _slice(text: str, entity: Mapping[str, Any]) -> str:
    raw = text.encode("utf-16-le")
    start = int(entity.get("offset", 0))
    end = start + int(entity.get("length", 0))
    return raw[start * 2 : end * 2].decode("utf-16-le", errors="ignore")


def first_url(text: str, entities: Sequence[Mapping[str, Any]]) -> str | None:
    for entity in sorted(entities, key=lambda e: int(e.get("offset", 0))):
        if entity.get("type") == "text_link" and entity.get("url"):
            return str(entity["url"])
        if entity.get("type") == "url":
            found = _slice(text, entity)
            return (
                found if found.lower().startswith(("http://", "https://")) else f"https://{found}"
            )
    match = _URL.search(text)
    return match.group(0) if match else None


def link_preview(post: TelegramPost, mode: str) -> dict[str, Any]:
    """auto: preview the source's own preview link, else the first link of its text; with no
    link the preview is off — otherwise Telegram would preview the attribution link."""
    if mode == "off":
        return {"is_disabled": True}
    url = (post.meta or {}).get("link_preview_url") or first_url(
        post.text or post.caption or "", post.entities or []
    )
    href = safe_href(str(url)) if url else None
    return {"url": href} if href else {"is_disabled": True}


def media_items(post: TelegramPost) -> list[MediaItem]:
    return [MediaItem.from_dict(m) for m in (post.media or [])]


def item_captions(post: TelegramPost) -> dict[int, str]:
    """Album items with a caption of their own, other than the album caption (the first
    captioned item, which carries the attributed caption)."""
    out = {}
    captioned = sorted(
        (m for m in post.media or [] if m.get("caption")), key=lambda m: int(m["message_id"])
    )
    for item in captioned[1:]:
        out[int(item["message_id"])] = entities_to_html(
            str(item["caption"]), item.get("caption_entities") or []
        )
    return out


def news_html(post: TelegramPost, mode: Mode) -> tuple[str, str | None, str | None]:
    """(body HTML, headline, status label) for the mode the post is published in."""
    if mode.uses_ai and post.ai_output and post.ai_output.get("text"):
        status = Verification(post.verification or Verification.UNVERIFIED.value).label_fa
        headline = post.ai_output.get("headline")
        return plain_to_html(str(post.ai_output["text"])), headline, status
    text = post.text if post.text else (post.caption or "")
    return entities_to_html(text, post.entities or []), None, None


def is_protected(post: TelegramPost) -> bool:
    return bool((post.meta or {}).get("protected_content"))


def plan_input(
    post: TelegramPost,
    ctx: PostContext,
    renderer: Renderer,
    cfg: AppConfig,
    *,
    correction: bool = False,
    text_only: bool = False,
) -> PlanInput:
    mode = Mode(post.mode_used or Mode.COPY.value)
    body_html, headline, status = news_html(post, mode)
    body = renderer.body(
        body_html=body_html, headline=headline, status_label=status, correction=correction
    )
    source_url = post.source_message_url if ctx.source_settings.add_source_link else None
    username = post.chat_username or (ctx.source.username if ctx.source else None)
    title = (ctx.source.title if ctx.source else None) or username or str(post.chat_id)
    footer = renderer.footer(
        Attribution(
            source_username=username,
            source_title=title,
            source_url=source_url,
            cta_text=ctx.destination_settings.cta_text,
            destination_username=(
                ctx.destination.username if ctx.source_settings.add_destination_link else None
            ),
        )
    )
    # protected content (the source forbids forwarding and saving): its media is not re-sent —
    # re-uploading by file_id would get around the source's own restriction (DECISIONS D-12)
    text_only = text_only or is_protected(post)
    return PlanInput(
        chat_id=ctx.destination.chat_id,
        source_chat_id=post.chat_id,
        media=[] if text_only else media_items(post),
        body=body,
        footer=footer,
        head=f"🎤 <b>{esc(headline)}</b>" if headline else None,
        preserve_media=ctx.source_settings.preserve_media and not text_only,
        overflow=ctx.destination_settings.caption_overflow,
        can_truncate=source_url is not None,
        show_caption_above_media=bool((post.meta or {}).get("show_caption_above_media")),
        link_preview=link_preview(post, cfg.pipeline.publish.link_preview),
        item_captions=item_captions(post),
    )


# ---------------------------------------------------------------- Phase 2: public sources


def article_parts(article: Article) -> tuple[str, str | None, str]:
    """(headline, summary, status label) in the mode the article is published in. Without an
    AI text (COPY, or an admin approved it without one) the source's own headline is used."""
    status = Verification(article.verification or Verification.UNVERIFIED.value).label_fa
    mode = Mode(article.mode_used or Mode.COPY.value)
    output = article.ai_output or {}
    if mode.uses_ai and output.get("text"):
        headline = str(output.get("headline") or "").strip() or article.title
        return headline, str(output["text"]), status
    return article.title, None, status


def article_site(article: Article) -> str:
    return article.site_name or site_of(article.url) or "-"


def article_plan_input(
    article: Article,
    *,
    destination: Channel,
    destination_settings: DestinationConfig,
    renderer: Renderer,
    cfg: AppConfig,
    correction: bool = False,
) -> PlanInput:
    """One text message: 🎤 headline, summary, the limited excerpt, 📌 status, then the
    attribution with the article's link (D-18). Telegram shows the article's own link preview
    (``articles.link_preview: article``) — the bot never copies its picture or text."""
    headline, summary, status = article_parts(article)
    body = renderer.article_body(
        headline=headline,
        summary=summary,
        excerpt=article.excerpt,
        status_label=status,
        correction=correction,
    )
    footer = renderer.article_footer(
        site_name=article_site(article),
        url=article.url,
        cta_text=destination_settings.cta_text,
        destination_username=destination.username,
    )
    preview: dict[str, Any] = (
        {"url": article.url}
        if cfg.pipeline.articles.link_preview == "article"
        else {"is_disabled": True}
    )
    return PlanInput(
        chat_id=destination.chat_id,
        source_chat_id=0,
        media=[],
        body=body,
        footer=footer,
        head=None,
        preserve_media=False,
        overflow=destination_settings.caption_overflow,
        can_truncate=True,
        show_caption_above_media=False,
        link_preview=preview,
    )
