"""Closed sets of values used across the code base (stored as plain strings in the DB)."""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    OFFICIAL_PLATFORM = "official_platform"  # PlayStation, Xbox, Nintendo
    OFFICIAL_STORE = "official_store"  # Steam, Epic Games Store
    OFFICIAL_PUBLISHER = "official_publisher"  # a publisher or studio
    TRADE_PRESS = "trade_press"
    SPECIALIZED_MEDIA = "specialized_media"
    ENTERTAINMENT_MEDIA = "entertainment_media"  # games besides films, TV, tech


OFFICIAL_SOURCES: frozenset[SourceType] = frozenset(
    {SourceType.OFFICIAL_PLATFORM, SourceType.OFFICIAL_STORE, SourceType.OFFICIAL_PUBLISHER}
)


class SourceScope(StrEnum):
    GAMING = "gaming"  # the feed is about games: rejected only when clearly off-topic
    MIXED = "mixed"  # an item must show that it is about gaming


class Transport(StrEnum):
    """How items of a source are obtained."""

    RSS = "rss"
    API = "api"  # interface only (Phase 4: free games, release calendar)


class Decision(StrEnum):
    """What the rule-based classification says about an item (domain/gaming.py)."""

    PUBLISH = "publish"
    HELD = "held"
    FILTERED = "filtered"
    IRRELEVANT = "irrelevant"


class ArticleStatus(StrEnum):
    NEW = "new"  # stored, waiting for classification
    AI_PENDING = "ai_pending"  # waiting for its English base text
    PENDING_REVIEW = "pending_review"  # waiting for an admin (a review card)
    REJECTED = "rejected"  # an admin said no
    QUEUED = "queued"  # may be published: waiting for translation or for its turn
    PUBLISHED = "published"  # sent to a channel
    PREVIEWED = "previewed"  # a dry run showed it instead of sending it (never sent later)
    BASELINE = "baseline"  # first fetch of a source: stored and marked seen, never published
    DUPLICATE = "duplicate"
    MERGED = "merged"  # the same news as a story we already have: no post of its own
    IRRELEVANT = "irrelevant"  # not about gaming
    FILTERED = "filtered"  # guides, lists, deals, sponsored, columns, piracy
    HELD = "held"  # sensitive (no AI key yet) or manual mode: only a human may publish it
    THROTTLED = "throttled"  # the source produced an abnormal burst
    STALE = "stale"  # older than MAX_ARTICLE_AGE_HOURS when first seen
    EXPIRED = "expired"  # older than MAX_ARTICLE_AGE_HOURS when its turn to publish came
    SKIPPED = "skipped"  # over MAX_POSTS_PER_RUN for too long, or publishing is not allowed
    FAILED = "failed"  # publishing failed permanently
    UNCERTAIN = "uncertain"  # the send may or may not have happened: never re-sent automatically


#: Statuses that mean "this content reached (or may have reached) a channel".
PUBLISHED_LIKE: frozenset[ArticleStatus] = frozenset(
    {ArticleStatus.PUBLISHED, ArticleStatus.UNCERTAIN}
)


class DedupLevel(StrEnum):
    EXACT = "exact"  # level 1: same URL / canonical URL / content hash
    NEAR = "near"  # level 2: similar title and text (SimHash + Jaccard, title ratio)
    EVENT = "event"  # level 3: same event (domain/stories.py): status "merged"


class PostStatus(StrEnum):
    CLAIMED = "claimed"  # claimed by a run, the send is in progress
    SENT = "sent"
    DRY_RUN = "dry_run"  # shown in a dry run; holds the slot so it is never sent later
    FAILED = "failed"  # definitely not sent; may be retried while attempts remain
    UNCERTAIN = "uncertain"  # the outcome is unknown; never retried automatically


class ChannelRole(StrEnum):
    TEST = "test"
    LANGUAGE = "language"  # the public channel of one language (Phase 2); none is "main"
    PREVIEW = "preview"  # a virtual channel for dry runs without a configured channel


class PublishMode(StrEnum):
    """WANGER_GAMING_PUBLISH_MODE ."""

    DRY_RUN = "dry_run"  # default: everything but the send; posts are printed
    TEST = "test"  # send to WANGER_GAMING_TELEGRAM_TEST_CHANNEL_ID only
    MAIN = "main"  # every enabled language's own channel: refused until Phase 2 and the owner's go


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Stage(StrEnum):
    INGEST = "ingest"
    CLASSIFY = "classify"
    AI = "ai"
    REVIEW = "review"
    PUBLISH = "publish"


class RunStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"  # finished, but some sources or posts failed
    FAILED = "failed"
    SKIPPED_LOCKED = "skipped_locked"
    STANDBY = "standby"  # the always-on server runs the bot; this scheduled run did nothing


class EventType(StrEnum):
    ANNOUNCEMENT = "announcement"
    RELEASE = "release"
    RELEASE_DATE = "release_date"
    DELAY = "delay"
    CANCELLATION = "cancellation"
    UPDATE_PATCH = "update_patch"
    DLC = "dlc"
    TRAILER = "trailer"
    REVIEW_ROUNDUP = "review_roundup"
    FREE_GAME = "free_game"
    SALE = "sale"
    HARDWARE = "hardware"
    SUBSCRIPTION = "subscription"
    STUDIO_BUSINESS = "studio_business"
    ACQUISITION = "acquisition"
    LAYOFFS = "layoffs"
    SERVER_SHUTDOWN = "server_shutdown"
    ESPORTS = "esports"
    RUMOR_LEAK = "rumor_leak"
    LEGAL = "legal"
    SECURITY_BREACH = "security_breach"
    OBITUARY = "obituary"
    OTHER = "other"


#: Always a human's decision. config/gaming.yaml may add events to this set, never remove one.
ALWAYS_SENSITIVE: frozenset[EventType] = frozenset(
    {
        EventType.RUMOR_LEAK,
        EventType.LAYOFFS,
        EventType.LEGAL,
        EventType.SECURITY_BREACH,
        EventType.OBITUARY,
    }
)


class DeliveryStatus(StrEnum):
    """One item in one language. Each language goes its own way."""

    TRANSLATE = "translate"  # waiting for its translation (and the checks of it)
    READY = "ready"  # the checked text exists, waiting for its turn
    SENT = "sent"
    PREVIEWED = "previewed"
    REJECTED = "rejected"  # the translation failed the checks: only this language stops
    EXPIRED = "expired"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


OPEN_DELIVERIES = (DeliveryStatus.TRANSLATE, DeliveryStatus.READY)


class ReviewAction(StrEnum):
    APPROVE = "approve"
    PUBLISH = "publish"
    EDIT = "edit"
    REJECT = "reject"
