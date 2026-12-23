"""Closed sets of values used across the code base (stored as plain strings in the DB)."""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    OFFICIAL_CENTRAL_BANK = "official_central_bank"
    OFFICIAL_STATISTICS = "official_statistics"
    OFFICIAL_REGULATOR = "official_regulator"
    OFFICIAL_ENERGY_AGENCY = "official_energy_agency"
    FINANCIAL_NEWS = "financial_news"
    CRYPTO_MEDIA = "crypto_media"
    GENERAL_NEWS = "general_news"

    @property
    def is_official(self) -> bool:
        """The institution itself (its decisions and data are primary, not reported)."""
        return self.value.startswith("official_")


class Transport(StrEnum):
    """How items of a source are obtained. Pages are never scraped."""

    RSS = "rss"
    API = "api"  # interface only (Phase 4: a free, permitted data API)


class ArticleStatus(StrEnum):
    NEW = "new"  # stored, waiting for classification
    QUEUED = "queued"  # classified, waiting for its publish job
    PUBLISHED = "published"  # sent to a channel
    PREVIEWED = "previewed"  # a dry run showed it instead of sending it (never sent later)
    BASELINE = "baseline"  # first fetch of a source: stored and marked seen, never published
    DUPLICATE = "duplicate"
    HELD = "held"  # sensitive: never published without a human (the review cards are Phase 2)
    REJECTED = "rejected"  # promotion, technical analysis, small move, or not market news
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
    EVENT = "event"  # level 3: same event (Phase 3, clustering) — not built yet


class PostStatus(StrEnum):
    CLAIMED = "claimed"  # claimed by a run, the send is in progress
    SENT = "sent"
    DRY_RUN = "dry_run"  # shown in a dry run; holds the slot so it is never sent later
    FAILED = "failed"  # definitely not sent; may be retried while attempts remain
    UNCERTAIN = "uncertain"  # the outcome is unknown; never retried automatically


class ChannelRole(StrEnum):
    TEST = "test"
    MAIN = "main"
    PREVIEW = "preview"  # a virtual channel for dry runs without a configured channel


class PublishMode(StrEnum):
    """WANGER_TRADE_PUBLISH_MODE."""

    DRY_RUN = "dry_run"  # default: everything but the send; posts are printed
    TEST = "test"  # send to WANGER_TRADE_TELEGRAM_TEST_CHANNEL_ID only
    MAIN = "main"  # refused until Phase 2 (translation) and the owner's go


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Stage(StrEnum):
    INGEST = "ingest"
    CLASSIFY = "classify"
    PUBLISH = "publish"


class RunStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"  # finished, but some sources or posts failed
    FAILED = "failed"
    SKIPPED_LOCKED = "skipped_locked"
    STANDBY = "standby"  # the always-on server is alive: a scheduled run does nothing


class EventType(StrEnum):
    RATE_DECISION = "rate_decision"
    ECONOMIC_DATA = "economic_data"
    CENTRAL_BANK_SPEECH = "central_bank_speech"
    PRICE_MOVE = "price_move"
    ETF_FLOW = "etf_flow"
    LISTING_DELISTING = "listing_delisting"
    EARNINGS = "earnings"
    MERGER_ACQUISITION = "merger_acquisition"
    IPO = "ipo"
    REGULATION = "regulation"
    LAWSUIT_ENFORCEMENT = "lawsuit_enforcement"
    HACK_EXPLOIT = "hack_exploit"
    BANKRUPTCY_INSOLVENCY = "bankruptcy_insolvency"
    EXCHANGE_OUTAGE = "exchange_outage"
    PROTOCOL_UPGRADE = "protocol_upgrade"
    OPEC_SUPPLY = "opec_supply"
    SANCTIONS_TARIFFS = "sanctions_tariffs"
    ANALYST_OPINION = "analyst_opinion"
    RUMOR = "rumor"
    OTHER = "other"


#: Always a human decision; config/editorial.yaml can add types, never remove one of these.
MANDATORY_REVIEW: frozenset[EventType] = frozenset(
    {
        EventType.RUMOR,
        EventType.ANALYST_OPINION,
        EventType.LAWSUIT_ENFORCEMENT,
        EventType.HACK_EXPLOIT,
        EventType.BANKRUPTCY_INSOLVENCY,
        EventType.SANCTIONS_TARIFFS,
    }
)
#: From the institution itself these are facts, not reports: a sensitive word that appears only
#: in the body ("tariffs" in a CPI release) does not hold them.
OFFICIAL_FACTS: frozenset[EventType] = frozenset({EventType.RATE_DECISION, EventType.ECONOMIC_DATA})
