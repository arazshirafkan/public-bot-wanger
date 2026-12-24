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
    NEW = "new"  # stored, passed the screening, waiting for the queue stage
    AI_PENDING = "ai_pending"  # waiting for its Persian summary
    PENDING_REVIEW = "pending_review"  # waiting for a human decision (a review card)
    QUEUED = "queued"  # ready, waiting for its publish job
    PUBLISHED = "published"  # sent to a channel
    PREVIEWED = "previewed"  # a dry run showed it instead of sending it (never sent later)
    BASELINE = "baseline"  # first fetch of a source: stored and marked seen, never published
    DUPLICATE = "duplicate"
    MERGED = "merged"  # another report of a story: it strengthens the story's post
    HELD = "held"  # sensitive, just stored: on its way to a human (never to "queued" alone)
    REJECTED = "rejected"  # advertising, small move, not market news … or a human said no
    THROTTLED = "throttled"  # the source produced an abnormal burst
    STALE = "stale"  # older than MAX_ARTICLE_AGE_HOURS when first seen
    EXPIRED = "expired"  # older than MAX_ARTICLE_AGE_HOURS when its turn to publish came
    SKIPPED = "skipped"  # its market is switched off (/markets), or publishing is not allowed
    FAILED = "failed"  # publishing failed permanently
    UNCERTAIN = "uncertain"  # the send may or may not have happened: never re-sent automatically


#: Statuses that mean "this content reached (or may have reached) a channel".
PUBLISHED_LIKE: frozenset[ArticleStatus] = frozenset(
    {ArticleStatus.PUBLISHED, ArticleStatus.UNCERTAIN}
)


class StoryRole(StrEnum):
    """What a report is to its story."""

    LEAD = "lead"  # the story's post is made from it
    SUPPORT = "support"  # the same news elsewhere: no post, more confidence
    UPDATE = "update"  # something new for a published story: a reply under its post
    CONTRADICTION = "contradiction"  # states a figure or a decision differently: a human decides


class StoryStatus(StrEnum):
    OPEN = "open"
    PUBLISHED = "published"


class DedupLevel(StrEnum):
    EXACT = "exact"  # level 1: same URL / canonical URL / content hash
    NEAR = "near"  # level 2: similar title and text (SimHash + Jaccard, title ratio)


class PostStatus(StrEnum):
    CLAIMED = "claimed"  # claimed by a run, the send is in progress
    SENT = "sent"
    DRY_RUN = "dry_run"  # shown in a dry run; holds the slot so it is never sent later
    FAILED = "failed"  # definitely not sent; may be retried while attempts remain
    UNCERTAIN = "uncertain"  # the outcome is unknown; never retried automatically


class ChannelRole(StrEnum):
    TEST = "test"
    MAIN = "main"
    EDITION = "edition"  # an extra channel (config/channels.yaml)
    PREVIEW = "preview"  # a virtual channel for dry runs without a configured channel


class PublishMode(StrEnum):
    """WANGER_TRADE_PUBLISH_MODE."""

    DRY_RUN = "dry_run"  # default: everything but the send; posts are printed
    TEST = "test"  # send to WANGER_TRADE_TELEGRAM_TEST_CHANNEL_ID only
    MAIN = "main"  # the main channel: checked Persian posts only, switched on by the owner


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Stage(StrEnum):
    INGEST = "ingest"
    CLASSIFY = "classify"
    AI = "ai"  # Persian summary + guards + scores
    REVIEW = "review"  # human decisions
    PUBLISH = "publish"


class SummaryOrigin(StrEnum):
    AI = "ai"
    REWRITE = "rewrite"
    HUMAN = "human"
    TRANSLATION = "translation"  # of the checked Persian text, for an extra channel


class ReviewAction(StrEnum):
    APPROVE = "approve"
    PUBLISH = "publish"
    EDIT = "edit"
    REJECT = "reject"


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
