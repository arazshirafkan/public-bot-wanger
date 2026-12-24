"""Closed sets of values used across the code base (stored as plain strings in the DB)."""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    OFFICIAL_GOVERNMENT = "official_government"
    OFFICIAL_UNIVERSITY = "official_university"
    OFFICIAL_SCHOLARSHIP = "official_scholarship"
    OFFICIAL_TEST = "official_test"
    MEDIA = "media"
    BLOG = "blog"

    @property
    def is_official(self) -> bool:
        """The institution itself: only its own word confirms a deadline or a visa rule."""
        return self.value.startswith("official_")


class Transport(StrEnum):
    """How items of a source are obtained. Only RSS/Atom is built (ADR-S04)."""

    RSS = "rss"
    API = "api"  # not built yet
    PAGE = "page"  # not built yet: a public page whose terms and robots.txt allow it


class ArticleStatus(StrEnum):
    NEW = "new"  # stored, waiting for classification
    AI_PENDING = "ai_pending"  # waiting for its Persian text
    QUEUED = "queued"  # classified, waiting for its publish job
    PUBLISHED = "published"  # sent to a channel
    PREVIEWED = "previewed"  # a dry run showed it instead of sending it (never sent later)
    BASELINE = "baseline"  # first fetch of a source: stored and marked seen, never published
    DUPLICATE = "duplicate"
    HELD = "held"  # only the owner may release it: visa, unofficial, unclear, a failed guard
    REJECTED = "rejected"  # promotion, upfront fee, not study news, not an opportunity
    THROTTLED = "throttled"  # the source produced an abnormal burst
    STALE = "stale"  # older than MAX_ARTICLE_AGE_HOURS when first seen
    EXPIRED = "expired"  # the deadline has passed, or the item grew too old in the queue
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
    EVENT = "event"  # level 3: the same opportunity, in other words (rules, no AI)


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
    """WANGER_STUDY_PUBLISH_MODE."""

    DRY_RUN = "dry_run"  # default: everything but the send; posts are printed
    TEST = "test"  # send to WANGER_STUDY_TELEGRAM_TEST_CHANNEL_ID only
    MAIN = "main"  # refused by the code until the owner orders it (ADR-S20)


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Stage(StrEnum):
    INGEST = "ingest"
    AI = "ai"
    REVIEW = "review"
    PUBLISH = "publish"


class SummaryOrigin(StrEnum):
    AI = "ai"
    REWRITE = "rewrite"  # the AI's second try, after the guard refused the first
    HUMAN = "human"


class ReviewAction(StrEnum):
    APPROVE = "approve"
    PUBLISH = "publish"
    EDIT = "edit"
    REJECT = "reject"


class ReplyKind(StrEnum):
    """Why a post answers an earlier one."""

    DEADLINE = "deadline"  # a short correction: the date readers saw is no longer right
    CONFIRMED = "confirmed"  # the institution itself confirms our early report
    UPDATE = "update"  # more about the same opportunity


class NoticeKind(StrEnum):
    """Messages that are not news items (``notices``)."""

    REMINDER = "reminder"
    CALENDAR = "calendar"
    WEEKLY = "weekly"
    OWNER_REPORT = "owner_report"
    PERSONAL = "personal"  # a user's reminder
    PERSONAL_CHANGE = "personal_change"  # a saved opportunity has another deadline


class BroadcastStatus(StrEnum):
    DRAFT = "draft"  # waiting for the owner's confirmation
    SENDING = "sending"
    DONE = "done"
    CANCELLED = "cancelled"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    SENT = "sent"
    FAILED = "failed"
    UNCERTAIN = "uncertain"  # may have arrived: not sent again


class RunStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"  # finished, but some sources or posts failed
    FAILED = "failed"
    SKIPPED_LOCKED = "skipped_locked"
    STANDBY = "standby"  # the always-on server is alive: a scheduled run does nothing


class DeadlineStatus(StrEnum):
    """What the source's words allow us to say about one deadline."""

    EXACT = "exact"  # day, month and year are stated and have one reading
    NO_YEAR = "no_year"  # "31 January": the year is never guessed
    NO_DAY = "no_day"  # "January 2027"
    AMBIGUOUS = "ambiguous"  # 03/04/2027: 3 April or March 4
    INVALID = "invalid"  # 31 February
    UNREADABLE = "unreadable"  # the text names a deadline in a form we cannot read
    ROLLING = "rolling"  # rolling admission, no fixed deadline


#: a deadline in one of these states is the owner's decision
UNCLEAR_DEADLINES: frozenset[DeadlineStatus] = frozenset(
    {
        DeadlineStatus.NO_YEAR,
        DeadlineStatus.NO_DAY,
        DeadlineStatus.AMBIGUOUS,
        DeadlineStatus.INVALID,
        DeadlineStatus.UNREADABLE,
    }
)
#: the category id that always needs the owner; config/categories.yaml cannot switch it off
VISA_CATEGORY = "visa"
