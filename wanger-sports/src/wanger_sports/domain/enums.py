"""Closed sets of values used across the code base (stored as plain strings in the DB)."""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    """Spec C2 (Source Type)."""

    SPORTS_NEWS_AGENCY = "sports_news_agency"
    SPORTS_NEWSPAPER = "sports_newspaper"
    OFFICIAL_LEAGUE = "official_league"
    OFFICIAL_CLUB = "official_club"
    OFFICIAL_FEDERATION = "official_federation"
    OFFICIAL_PLAYER_ACCOUNT = "official_player_account"
    SPORTS_TV = "sports_tv"
    SPECIALIZED_MEDIA = "specialized_media"
    STATISTICAL_PROVIDER = "statistical_provider"


class Transport(StrEnum):
    """How items of a source are obtained."""

    RSS = "rss"
    API = "api"  # interface only (later phase)
    SCRAPE = "scrape"  # interface only (later phase), never for paywalled content


class ArticleStatus(StrEnum):
    NEW = "new"  # stored, waiting for the queue stage
    AI_PENDING = "ai_pending"  # waiting for its Persian summary (Phase 2)
    PENDING_REVIEW = "pending_review"  # waiting for a human decision (Phase 2, spec C9)
    HELD = "held"  # manual mode: held until an admin publishes it
    REJECTED = "rejected"  # an admin said no
    QUEUED = "queued"  # ready, waiting for its publish job
    PUBLISHED = "published"  # sent to a channel
    PREVIEWED = "previewed"  # a dry run showed it instead of sending it (never sent later)
    BASELINE = "baseline"  # first fetch of a source: stored and marked seen, never published
    DUPLICATE = "duplicate"
    THROTTLED = "throttled"  # the source produced an abnormal burst
    STALE = "stale"  # older than MAX_ARTICLE_AGE_HOURS when first seen
    EXPIRED = "expired"  # older than MAX_ARTICLE_AGE_HOURS when its turn to publish came
    SKIPPED = "skipped"  # over MAX_POSTS_PER_RUN for too long, or publishing is not allowed
    FAILED = "failed"  # publishing failed permanently
    UNCERTAIN = "uncertain"  # the send may or may not have happened: never re-sent automatically
    MERGED = "merged"  # Phase 3: another report of a story; it strengthens the story's post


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
    """WANGER_SPORTS_PUBLISH_MODE (spec B2)."""

    DRY_RUN = "dry_run"  # default: everything but the send; posts are printed
    TEST = "test"  # send to WANGER_SPORTS_TELEGRAM_TEST_CHANNEL_ID only
    MAIN = "main"  # Phase 2: the main channel, switched on by the owner (Persian posts only)


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Stage(StrEnum):
    INGEST = "ingest"
    CLASSIFY = "classify"
    AI = "ai"  # Phase 2: Persian summary + guard + scores
    REVIEW = "review"  # Phase 2: human decisions
    PUBLISH = "publish"


class SummaryOrigin(StrEnum):
    AI = "ai"
    REWRITE = "rewrite"
    HUMAN = "human"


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
    STANDBY = "standby"  # Phase 7: a scheduled run while the always-on server is alive


class EventType(StrEnum):
    """Spec C4. Detected by the AI from Phase 2 ("Breaking" is a flag, not a type)."""

    MATCH_RESULT = "match_result"
    MATCH_PREVIEW = "match_preview"
    MATCH_REPORT = "match_report"
    FIXTURE = "fixture"
    TRANSFER = "transfer"
    TRANSFER_RUMOR = "transfer_rumor"
    INJURY = "injury"
    SUSPENSION = "suspension"
    TEAM_NEWS = "team_news"
    LINEUP = "lineup"
    PRESS_CONFERENCE = "press_conference"
    CONTRACT = "contract"
    RETIREMENT = "retirement"
    COACHING_CHANGE = "coaching_change"
    TOURNAMENT_NEWS = "tournament_news"
    RANKING_UPDATE = "ranking_update"
    RECORD = "record"
    AWARD = "award"
    OFFICIAL_STATEMENT = "official_statement"
    DEATH_OBITUARY = "death_obituary"
    LEGAL_DISCIPLINARY = "legal_disciplinary"
    OTHER = "other"


class StoryRole(StrEnum):
    """Phase 3: what a report is to its story."""

    LEAD = "lead"  # the report the story's post is made from
    SUPPORT = "support"  # the same news from another source: raises confidence, no post
    UPDATE = "update"  # something new for a published story: a reply post under it
    CONTRADICTION = "contradiction"  # states a fact differently: a human decides


class StoryStatus(StrEnum):
    OPEN = "open"
    PUBLISHED = "published"
    CLOSED = "closed"
