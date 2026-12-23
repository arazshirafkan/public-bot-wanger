"""A stored post + its channels → the HTML parts the planner needs (news part, attribution,
media, link preview). Shared by publishing, edits and corrections.

Phase 2 (docs/DECISIONS.md D-26): the destination is the active channel of the post's language
(``scene``) — or, for an edit or a correction, the channel it was published in — and its
templates and status labels are that channel's language."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wanger_rapnews.channel_settings import DestinationConfig, SourceSettings
from wanger_rapnews.config.models import AppConfig, LanguagePack
from wanger_rapnews.core.telegram_html import esc, safe_href
from wanger_rapnews.destinations import destination_for, destination_of_chat
from wanger_rapnews.enums import Mode, SendKind, SendStatus, Verification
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
    #: Phase 2 (D-26): the destination's language (templates, status labels)
    language: str = "fa"


async def published_chat(repos: Repos, post_id: uuid.UUID) -> int | None:
    """The chat a post's messages were sent to (edits and corrections go there, D-26)."""
    for row in await repos.published.for_post(post_id, SendKind.POST.value):
        if row.status == SendStatus.SENT.value:
            return row.destination_chat_id
    return None


async def load_context(
    repos: Repos, post: TelegramPost, cfg: AppConfig, *, chat_id: int | None = None
) -> PostContext | None:
    """None when there is no destination. ``chat_id``: the channel the post was published in
    (its edits and corrections go there, even after another channel took over its language);
    otherwise the active channel of the post's language (D-26)."""
    if chat_id is not None:
        target = await destination_of_chat(repos, cfg, chat_id)
    else:
        target = await destination_for(repos, cfg, post.scene)
    if target is None:
        return None
    source = await repos.channels.by_chat_id(post.chat_id)
    source_row = await repos.channels.source_settings(source.id) if source else None
    return PostContext(
        source=source,
        source_settings=SourceSettings.of(source_row, cfg.pipeline.defaults.source),
        destination=target.channel,
        destination_settings=target.settings,
        language=target.language,
    )


def status_label(
    value: str | None, pack: LanguagePack | None = None, *, icons: bool = False
) -> str:
    """The «📌» value in the channel's language (Persian without a pack). ``icons`` (Phase 3,
    spec §11): the status's colour after it — «تأییدشده 🔵»."""
    verification = Verification(value or Verification.UNVERIFIED.value)
    label = pack.status[verification] if pack is not None else verification.label_fa
    return f"{label} {verification.icon}" if icons else label


def shows_breaking(item: TelegramPost | Article, cfg: AppConfig) -> bool:
    """«🚨 خبر فوری» on top (Phase 4, D-38): its event was breaking news when it went out.
    Never on a COPY post (it is published as its source wrote it): status.py marks only items
    that show a «📌» line."""
    return item.breaking_at is not None and cfg.pipeline.breaking.enabled


def status_icons(cfg: AppConfig) -> bool:
    intelligence = cfg.pipeline.intelligence
    return intelligence.enabled and intelligence.status_icons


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


#: Phase 5 (D-43): the admin's text of ``/correct <id> edit`` — ``meta["correction"]``
CORRECTION_META = "correction"
#: the longest first line that counts as the corrected headline («headline», blank line, text)
CORRECTED_HEADLINE_MAX = 150


def split_correction(text: str) -> tuple[str | None, str]:
    """(headline, body) of an admin's corrected text: a short first line followed by an empty
    line is the headline; otherwise it is all body (the old headline stays)."""
    head, sep, rest = text.strip().partition("\n\n")
    if sep and rest.strip() and "\n" not in head and len(head.strip()) <= CORRECTED_HEADLINE_MAX:
        return head.strip(), rest.strip()
    return None, text.strip()


def admin_correction(item: TelegramPost | Article) -> tuple[str | None, str] | None:
    """The admin's corrected (headline, body) of a published item, None when there is none."""
    correction = (item.meta or {}).get(CORRECTION_META)
    if not isinstance(correction, dict) or not str(correction.get("text") or "").strip():
        return None
    return split_correction(str(correction["text"]))


def news_html(
    post: TelegramPost, mode: Mode, pack: LanguagePack | None = None, *, icons: bool = False
) -> tuple[str, str | None, str | None]:
    """(body HTML, headline, status label) for the mode the post is published in. Phase 5: an
    admin's correction (``/correct <id> edit``) replaces the text; the «📌» line stays."""
    corrected = admin_correction(post)
    if corrected is not None:
        headline, text = corrected
        ai = mode.uses_ai and bool(post.ai_output and post.ai_output.get("text"))
        status = status_label(post.verification, pack, icons=icons) if ai else None
        if headline is None and ai and post.ai_output:
            headline = post.ai_output.get("headline")
        return plain_to_html(text), headline, status
    if mode.uses_ai and post.ai_output and post.ai_output.get("text"):
        status = status_label(post.verification, pack, icons=icons)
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
    body_html, headline, status = news_html(
        post, mode, cfg.languages.pack(ctx.language), icons=status_icons(cfg)
    )
    body = renderer.body(
        body_html=body_html,
        headline=headline,
        status_label=status,
        correction=correction,
        language=ctx.language,
        breaking=shows_breaking(post, cfg),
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
        ),
        language=ctx.language,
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


def article_parts(
    article: Article, pack: LanguagePack | None = None, *, icons: bool = False
) -> tuple[str, str | None, str]:
    """(headline, summary, status label) in the mode the article is published in. Without an
    AI text (COPY, or an admin approved it without one) the source's own headline is used."""
    status = status_label(article.verification, pack, icons=icons)
    mode = Mode(article.mode_used or Mode.COPY.value)
    output = article.ai_output or {}
    corrected = admin_correction(article)  # Phase 5 (D-43): the admin's text wins
    if corrected is not None:
        headline, text = corrected
        if headline is None:
            headline = (
                str(output.get("headline") or "").strip() if mode.uses_ai else ""
            ) or article.title
        return headline, text, status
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
    language: str | None = None,
) -> PlanInput:
    """One text message: 🎤 headline, summary, the limited excerpt, 📌 status, then the
    attribution with the article's link (D-18). Telegram shows the article's own link preview
    (``articles.link_preview: article``) — the bot never copies its picture or text.
    ``language``: the channel's (D-26; None → the article's scene)."""
    code = cfg.languages.code(language or article.scene)
    headline, summary, status = article_parts(
        article, cfg.languages.pack(code), icons=status_icons(cfg)
    )
    body = renderer.article_body(
        headline=headline,
        summary=summary,
        excerpt=article.excerpt,
        status_label=status,
        correction=correction,
        language=code,
        breaking=shows_breaking(article, cfg),
    )
    footer = renderer.article_footer(
        site_name=article_site(article),
        url=article.url,
        cta_text=destination_settings.cta_text,
        destination_username=destination.username,
        language=code,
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


def post_footer(post: TelegramPost, ctx: PostContext, renderer: Renderer) -> str:
    """The attribution + CTA of a post (Phase 5: under a correction note, golden rule 4) — the
    same block ``plan_input`` puts under the post."""
    source_url = post.source_message_url if ctx.source_settings.add_source_link else None
    username = post.chat_username or (ctx.source.username if ctx.source else None)
    title = (ctx.source.title if ctx.source else None) or username or str(post.chat_id)
    return renderer.footer(
        Attribution(
            source_username=username,
            source_title=title,
            source_url=source_url,
            cta_text=ctx.destination_settings.cta_text,
            destination_username=(
                ctx.destination.username if ctx.source_settings.add_destination_link else None
            ),
        ),
        language=ctx.language,
    )
