"""What Phase 3 needs to know about an item (a channel post or a public-source article): its
text, scene, categories, time and source — read the same way for both, so a post and an
article about one release meet in one event (cross-type dedup, D-31)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from wanger_rapnews.channel_settings import SourceSettings
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import ArticleStatus, ItemKind, PostStatus, Reliability
from wanger_rapnews.processing.articles import article_reliability, article_text
from wanger_rapnews.publishing.edits import post_text
from wanger_rapnews.sources.articles import site_of
from wanger_rapnews.storage.models import Article, TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

#: a lead in one of these is still the event's post (or an admin decided about it): a new
#: item about the same event is a duplicate. A failed lead gives its place to the next item.
ALIVE_POST = frozenset(
    {
        PostStatus.RECEIVED.value,
        PostStatus.BUFFERED.value,
        PostStatus.PROCESSING.value,
        PostStatus.PENDING_REVIEW.value,
        PostStatus.APPROVED.value,
        PostStatus.PUBLISHED.value,
        PostStatus.UNCERTAIN.value,
        PostStatus.REJECTED.value,
    }
)
ALIVE_ARTICLE = frozenset(
    {
        ArticleStatus.RECEIVED.value,
        ArticleStatus.PROCESSING.value,
        ArticleStatus.PENDING_REVIEW.value,
        ArticleStatus.APPROVED.value,
        ArticleStatus.PUBLISHED.value,
        ArticleStatus.UNCERTAIN.value,
        ArticleStatus.REJECTED.value,
    }
)
_FIRST_LINE = re.compile(r"[^\n]+")


@dataclass(frozen=True, slots=True)
class ItemRef:
    kind: ItemKind
    id: uuid.UUID

    @classmethod
    def post(cls, post_id: uuid.UUID) -> ItemRef:
        return cls(ItemKind.POST, post_id)

    @classmethod
    def article(cls, article_id: uuid.UUID) -> ItemRef:
        return cls(ItemKind.ARTICLE, article_id)

    @property
    def is_post(self) -> bool:
        return self.kind is ItemKind.POST

    def ids(self) -> dict[str, Any]:
        """The keyword arguments of the repositories (``post_id=`` / ``article_id=``)."""
        return {"post_id": self.id} if self.is_post else {"article_id": self.id}

    def columns(self) -> dict[str, Any]:
        """The columns of an ``event_members`` / ``embeddings`` row."""
        return {"telegram_post_id": self.id} if self.is_post else {"article_id": self.id}

    def ai_ids(self) -> tuple[uuid.UUID | None, uuid.UUID | None]:
        """(post_id, article_id) of its ``ai_runs`` rows."""
        return (self.id, None) if self.is_post else (None, self.id)

    @property
    def short(self) -> str:
        return short_id(self.id)

    @property
    def label_fa(self) -> str:
        return "پست" if self.is_post else "خبر"


@dataclass(frozen=True, slots=True)
class Described:
    ref: ItemRef
    scene: str
    title: str
    text: str
    categories: tuple[str, ...]
    rumor: bool
    when: datetime
    source_key: str
    source_name: str
    reliability: Reliability
    simhash: int | None
    forwarded_from: int | None
    status: str
    #: shown with a «📌» line (AI-mode posts and every article)
    has_line: bool
    admin_approved: bool

    def embed_text(self, limit: int) -> str:
        """The start of the text (it begins with the headline / first line)."""
        return (self.text or self.title)[:limit]


def _categories(classification: dict[str, Any] | None) -> tuple[str, ...]:
    return tuple(str(c) for c in (classification or {}).get("categories") or [])


def _rumor(classification: dict[str, Any] | None) -> bool:
    return bool((classification or {}).get("rumor"))


def _approved(review: dict[str, Any] | None) -> bool:
    return (review or {}).get("decision") == "approved"


def forwarded_chat(post: TelegramPost) -> int | None:
    origin = post.forward_origin or {}
    if origin.get("type") != "channel":
        return None
    chat_id = (origin.get("chat") or {}).get("id")
    return chat_id if isinstance(chat_id, int) else None


async def describe_post(repos: Repos, cfg: AppConfig, post: TelegramPost) -> Described:
    source = await repos.channels.by_chat_id(post.chat_id)
    settings = SourceSettings.of(
        await repos.channels.source_settings(source.id) if source else None,
        cfg.pipeline.defaults.source,
    )
    text = post_text(post)
    first = _FIRST_LINE.search(text)
    username = post.chat_username or (source.username if source else None)
    name = f"@{username}" if username else (source.title if source and source.title else "-")
    mode = (post.mode_used or "copy").lower()
    return Described(
        ref=ItemRef.post(post.id),
        scene=cfg.languages.code(post.scene),
        title=(first.group(0).strip() if first else "")[:300] or "-",
        text=text,
        categories=_categories(post.classification),
        rumor=_rumor(post.classification),
        when=post.date or post.created_at,
        source_key=f"chat:{post.chat_id}",
        source_name=name[:200],
        reliability=settings.reliability,
        simhash=post.simhash,
        forwarded_from=forwarded_chat(post),
        status=post.processing_status,
        has_line=mode != "copy" and bool((post.ai_output or {}).get("text")),
        admin_approved=_approved(post.review),
    )


async def describe_article(repos: Repos, cfg: AppConfig, article: Article) -> Described:
    source = await repos.sources.get(article.source_id) if article.source_id else None
    reliability = article_reliability(article, source, cfg.pipeline.sources.defaults.reliability)
    host = site_of(article.url) or "-"
    return Described(
        ref=ItemRef.article(article.id),
        scene=cfg.languages.code(article.scene),
        title=(article.title or "-")[:300],
        text=article_text(article),
        categories=_categories(article.classification),
        rumor=_rumor(article.classification),
        when=article.source_date or article.fetched_at,
        source_key=f"site:{host}",
        source_name=(article.site_name or host)[:200],
        reliability=reliability,
        simhash=article.simhash,
        forwarded_from=None,
        status=article.status,
        has_line=True,
        admin_approved=_approved(article.review),
    )


async def describe(repos: Repos, cfg: AppConfig, ref: ItemRef) -> Described | None:
    if ref.is_post:
        post = await repos.posts.get(ref.id)
        return await describe_post(repos, cfg, post) if post is not None else None
    article = await repos.articles.get(ref.id)
    return await describe_article(repos, cfg, article) if article is not None else None


def alive(ref: ItemRef, status: str) -> bool:
    return status in (ALIVE_POST if ref.is_post else ALIVE_ARTICLE)
