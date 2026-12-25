"""Value types shared by every layer (stored as their string values in the database)."""

from __future__ import annotations

from enum import StrEnum


class ChannelRole(StrEnum):
    SOURCE = "source"
    DESTINATION = "destination"


class Mode(StrEnum):
    """How a source post is turned into a destination post (spec §5)."""

    COPY = "copy"
    REWRITE = "rewrite"
    SUMMARIZE = "summarize"
    SMART = "smart"

    @property
    def uses_ai(self) -> bool:
        return self is not Mode.COPY


class EditBehavior(StrEnum):
    IGNORE = "ignore"
    UPDATE_DESTINATION = "update_destination"
    CREATE_CORRECTION = "create_correction"


class EditFallback(StrEnum):
    """What happens when editing the destination message fails (spec §4)."""

    LOG = "log"
    CORRECTION = "correction"


class CaptionOverflow(StrEnum):
    """COPY mode, text that does not fit a 1024-character caption (spec §4)."""

    SEPARATE_TEXT = "separate_text"  # media keeps a short attributed caption, the text follows
    TRUNCATE = "truncate"  # the text is shortened; the link to the original post stays


class PostStatus(StrEnum):
    """``telegram_posts.processing_status`` (spec §6, plus ``uncertain`` and
    ``ignored_unsupported``: docs/DECISIONS.md D-09)."""

    RECEIVED = "received"
    BUFFERED = "buffered"
    PROCESSING = "processing"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    PUBLISHED = "published"
    REJECTED = "rejected"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    IGNORED_DUPLICATE = "ignored_duplicate"
    IGNORED_LOOP = "ignored_loop"
    IGNORED_UNSUPPORTED = "ignored_unsupported"

    @property
    def final(self) -> bool:
        return self in FINAL_STATUSES


FINAL_STATUSES = frozenset(
    {
        PostStatus.PUBLISHED,
        PostStatus.REJECTED,
        PostStatus.FAILED,
        PostStatus.UNCERTAIN,
        PostStatus.IGNORED_DUPLICATE,
        PostStatus.IGNORED_LOOP,
        PostStatus.IGNORED_UNSUPPORTED,
    }
)


class SendStatus(StrEnum):
    """``published_posts.status``: claim → send → record (core rule "never post twice")."""

    CLAIMED = "claimed"
    SENT = "sent"
    FAILED = "failed"
    UNCERTAIN = "uncertain"  # may have been sent: never re-sent automatically


class SendKind(StrEnum):
    POST = "post"
    TEST = "test"
    EDIT = "edit"
    CORRECTION = "correction"
    ARTICLE = "article"  # Phase 2: a public-source item (headline + summary + excerpt + link)
    DAILY = "daily"  # Phase 5: the daily brief of one channel («🎤 Wanger Persian Rap Daily»)
    #: Phase 6 (D-47): a copy of published news in a routed channel (``route:<chat>:<item>``)
    ROUTED = "routed"
    #: D-59: one part of the weekly report to one admin (``weekly:<week>:<admin>:<part>``) —
    #: never a channel: left out of /analytics' channels and the metrics' "sent this week"
    REPORT = "report"


class JobKind(StrEnum):
    PROCESS = "process"
    PUBLISH = "publish"
    EDIT = "edit"
    #: Phase 2, public sources: an article is processed by the collector (scheduler role), so
    #: slow AI calls never delay channel posts; its publish job runs in the worker
    ARTICLE = "article"
    ARTICLE_PUBLISH = "article_publish"
    #: Phase 3 (D-32): entities and claims of an item that joined an event (one AI call),
    #: then the event's status; in the scheduler role with the article jobs (slow AI calls)
    INTEL = "intel"
    ARTICLE_INTEL = "article_intel"


#: job kinds whose subject is an ``articles`` row (``processing_jobs.article_id``)
ARTICLE_JOB_KINDS = frozenset(
    {JobKind.ARTICLE.value, JobKind.ARTICLE_PUBLISH.value, JobKind.ARTICLE_INTEL.value}
)
#: Phase 3: the jobs the collector runs after the article jobs (never the worker)
INTEL_JOB_KINDS = frozenset({JobKind.INTEL.value, JobKind.ARTICLE_INTEL.value})


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"  # will be retried (run_after)
    DEAD = "dead"  # dead letter: visible to admins (/failed), never retried automatically


class Verification(StrEnum):
    """The «📌 وضعیت» line (spec §5), only in REWRITE / SUMMARIZE / SMART. Phase 3 (spec §11,
    D-33) adds the sixth state, ``conflicting``: independent sources disagree — a human
    decides, the bot never picks a winner."""

    OFFICIAL = "official"
    CONFIRMED = "confirmed"
    REPORTED = "reported"
    RUMOR = "rumor"
    UNVERIFIED = "unverified"
    CONFLICTING = "conflicting"

    @property
    def label_fa(self) -> str:
        return {
            Verification.OFFICIAL: "رسمی",
            Verification.CONFIRMED: "تأییدشده",
            Verification.REPORTED: "گزارش",
            Verification.RUMOR: "شایعه",
            Verification.UNVERIFIED: "تأییدنشده",
            Verification.CONFLICTING: "متناقض",
        }[self]

    @property
    def icon(self) -> str:
        """Spec §11 (Phase 3): the six states' marks."""
        return {
            Verification.OFFICIAL: "🟢",
            Verification.CONFIRMED: "🔵",
            Verification.REPORTED: "🟡",
            Verification.RUMOR: "🟠",
            Verification.UNVERIFIED: "🔴",
            Verification.CONFLICTING: "⚠️",
        }[self]


class Category(StrEnum):
    """Spec §11 categories (used from Phase 2; Phase 1 tags with rules for statistics).

    "Release" (from custody) and "New Release" (a work) have different names on purpose.
    """

    NEW_RELEASE = "new_release"
    ALBUM = "album"
    EP = "ep"
    SINGLE = "single"
    MUSIC_VIDEO = "music_video"
    COLLABORATION = "collaboration"
    CONCERT = "concert"
    FESTIVAL = "festival"
    TOUR = "tour"
    INTERVIEW = "interview"
    DISS = "diss"
    DISS_RESPONSE = "diss_response"
    BEEF = "beef"
    LABEL = "label"
    CONTRACT = "contract"
    LEGAL = "legal"
    ARREST = "arrest"
    RELEASE_FROM_CUSTODY = "release_from_custody"
    DEATH = "death"
    INJURY = "injury"
    CONTROVERSY = "controversy"
    SOCIAL_MEDIA = "social_media"
    STREAMING = "streaming"
    CHART = "chart"
    AWARD = "award"
    DOCUMENTARY = "documentary"
    BIOGRAPHY = "biography"
    OTHER = "other"


# ------------------------------------------------------------------ Phase 2: public sources


class SourceKind(StrEnum):
    """A public source (spec §11, Phase 2): an RSS / Atom feed, or a web page that lists
    articles (fetched only when robots.txt allows it and an admin confirmed the site's terms)."""

    RSS = "rss"
    WEB = "web"


class Reliability(StrEnum):
    """How far a source's word goes (docs/DECISIONS.md D-20). It caps the «📌 وضعیت» line; it
    never confirms a claim by itself (spec §11: "priority alone confirms nothing")."""

    OFFICIAL = "official"  # the artist's / label's / organiser's own channel or site
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"  # gossip pages, unknown blogs: at most «تأییدنشده»

    @property
    def label_fa(self) -> str:
        return {
            Reliability.OFFICIAL: "رسمی (خود هنرمند یا لیبل)",
            Reliability.HIGH: "بالا",
            Reliability.MEDIUM: "متوسط",
            Reliability.LOW: "پایین",
        }[self]


class SourceScope(StrEnum):
    """Does the source cover Persian rap only? (the relevance filter, D-19)"""

    DEDICATED = "dedicated"  # only Persian rap: the relevance filter is skipped
    MIXED = "mixed"  # other topics too: every item must pass the relevance filter


class ArticleOrigin(StrEnum):
    FEED = "feed"  # an RSS / Atom entry
    WEB = "web"  # a page found on a web source's listing page
    MANUAL = "manual"  # an admin's /publish <url>


class ArticleStatus(StrEnum):
    """``articles.status``: the same flow as a channel post, plus two ways to be left out."""

    RECEIVED = "received"
    PROCESSING = "processing"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    PUBLISHED = "published"
    REJECTED = "rejected"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    IGNORED_DUPLICATE = "ignored_duplicate"
    IGNORED_IRRELEVANT = "ignored_irrelevant"  # not the channel's rap (relevance filter, D-26)
    IGNORED_OLD = "ignored_old"  # older than sources.max_age_hours, or in a first fetch (D-16)

    @property
    def final(self) -> bool:
        return self not in (
            ArticleStatus.RECEIVED,
            ArticleStatus.PROCESSING,
            ArticleStatus.PENDING_REVIEW,
            ArticleStatus.APPROVED,
        )


# ------------------------------------------------------------------ Phase 3: intelligence


class ItemKind(StrEnum):
    """What an event member is: a channel post or a public-source article."""

    POST = "post"
    ARTICLE = "article"


class MemberRole(StrEnum):
    """``event_members.role`` (D-29, D-31)."""

    LEAD = "lead"  # the item that is (or will be) the event's post
    DUPLICATE = "duplicate"  # the same news again: not published, counted as a source
    ADMIN = "admin"  # an admin linked it (/event … merge)


class LinkedBy(StrEnum):
    """How an item joined its event."""

    NEW = "new"  # it started the event
    EXACT = "exact"  # an exact copy (content hash)
    NEAR = "near"  # a near copy (SimHash)
    SEMANTIC = "semantic"  # the same event by meaning (embedding + names + time)
    ADMIN = "admin"


class EventState(StrEnum):
    OPEN = "open"
    MERGED = "merged"  # merged into another event (``merged_into``)


class ClaimKind(StrEnum):
    """What a claim is about (D-32): a small fixed vocabulary, so claims of two sources of one
    event can be compared without the AI deciding whether they agree."""

    RELEASE = "release"  # a work came out
    ANNOUNCEMENT = "announcement"  # a coming work / project was announced
    COLLABORATION = "collaboration"
    CONCERT = "concert"  # a concert, a festival appearance or a tour
    DISS = "diss"  # a diss track or a diss response
    BEEF = "beef"
    LABEL = "label"  # signing, contract, leaving a label
    LEGAL = "legal"
    ARREST = "arrest"
    RELEASE_FROM_CUSTODY = "release_from_custody"
    DEATH = "death"
    INJURY = "injury"
    AWARD = "award"
    CHART = "chart"
    STREAMING = "streaming"
    INTERVIEW = "interview"
    SOCIAL_MEDIA = "social_media"
    OTHER = "other"


class ClaimSlot(StrEnum):
    """Which part of the claim a value is (D-32)."""

    HAPPENED = "happened"  # the event itself ("X released Y")
    DATE = "date"
    TITLE = "title"
    ARTIST = "artist"
    TARGET = "target"  # the other party: the dissed artist, the featured artist, the label
    PLACE = "place"
    NUMBER = "number"  # a stream count, a chart position, an amount
    PLATFORM = "platform"


class Stance(StrEnum):
    SUPPORTS = "supports"
    DENIES = "denies"  # the source says it did NOT happen (a denial)


class ArtistCategory(StrEnum):
    """``artists.category`` (spec §2: rappers, producers, beatmakers, DJs, groups, singers)."""

    RAPPER = "rapper"
    PRODUCER = "producer"
    BEATMAKER = "beatmaker"
    DJ = "dj"
    GROUP = "group"
    SINGER = "singer"
    OTHER = "other"


class EntityKind(StrEnum):
    """``event_entities.kind``: which registry table ``entity_id`` points into."""

    ARTIST = "artist"
    LABEL = "label"
    TRACK = "track"
    ALBUM = "album"


class EntityRole(StrEnum):
    """An entity's part in an event (Phase 4 timelines use it)."""

    MAIN = "main"
    FEATURED = "featured"
    PRODUCER = "producer"
    TARGET = "target"  # the other side of a diss or a beef
    MENTIONED = "mentioned"


class WorkKind(StrEnum):
    """Tracks (one work) and albums (a collection) — spec §6 ``tracks`` / ``albums``."""

    SINGLE = "single"
    TRACK = "track"
    MUSIC_VIDEO = "music_video"
    ALBUM = "album"
    EP = "ep"
    MIXTAPE = "mixtape"

    @property
    def is_album(self) -> bool:
        return self in (WorkKind.ALBUM, WorkKind.EP, WorkKind.MIXTAPE)


class ReleaseStatus(StrEnum):
    """``tracks.status`` / ``albums.status`` (Phase 4 release intelligence)."""

    ANNOUNCED = "announced"
    RELEASED = "released"
    UNCONFIRMED = "unconfirmed"  # only rumours or unverified reports so far


class DissKind(StrEnum):
    """``disses.kind`` (Phase 4, D-41): what a source says happened between two artists."""

    DISS = "diss"  # a diss track (or a diss in a song, an interview, a post)
    DISS_RESPONSE = "diss_response"  # the text itself calls it an answer
    BEEF = "beef"  # a feud, without one diss named


class DissStatus(StrEnum):
    """A diss is «تأییدشده» only on the claim's own sources (D-41); otherwise Unconfirmed —
    never decided from similar texts or a guess (spec §11)."""

    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"


# ------------------------------------------------------------------ Phase 5: review and reports


class ReviewLevel(StrEnum):
    """How much a human looks at one category's news first (Phase 5, D-42). An item of several
    categories gets the strictest level; every other reason to review (sensitive, low scores,
    the post-check …) still applies at any level."""

    AUTOMATIC = "automatic"  # published at once when nothing else needs a human
    SEMI = "semi"  # the admins get the card; published after a delay unless one rejects it
    MANUAL = "manual"  # waits for an admin's ✅

    @property
    def rank(self) -> int:
        return {"automatic": 0, "semi": 1, "manual": 2}[self.value]


#: categories that are sensitive by nature (golden rule 8): always ``manual``, never lowered —
#: neither in pipeline.yaml nor with /review (``processing/review_levels.py``)
SENSITIVE_CATEGORIES = frozenset(
    {
        Category.DEATH,
        Category.ARREST,
        Category.LEGAL,
        Category.RELEASE_FROM_CUSTODY,
        Category.INJURY,
    }
)


class CorrectionKind(StrEnum):
    """``corrections.kind`` (Phase 5, D-43)."""

    EDIT = "edit"  # /correct <id> edit <text>: the published message gets the admin's text
    DELETE = "delete"  # /correct <id> delete: removed from the channel (or a withdrawal note)
    NOTE = "note"  # /correct <id> <text>: a «⚠️ اصلاح خبر» reply under the original
    SOURCE_EDIT = "source_edit"  # the source edited its post (CREATE_CORRECTION, Phase 1)
    EDIT_FALLBACK = "edit_fallback"  # an edit could not be applied: the correction message


class CorrectionStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"  # done as asked
    FALLBACK = "fallback"  # not possible as asked: the configured fallback was used
    FAILED = "failed"  # neither worked (the admins were told)


class CopyStatus(StrEnum):
    """``route_copies.status`` (Phase 6, D-47, D-48): one copy of one item in one routed
    channel."""

    PENDING = "pending"  # to be made (a translation) or sent / edited by the routes step
    REVIEW = "review"  # a translation waits for an admin's ✅ (golden rule 8)
    SENT = "sent"  # the channel shows it
    UNCERTAIN = "uncertain"  # Telegram's answer was lost: never sent again (golden rule 6)
    SKIPPED = "skipped"  # never sent: no AI after every attempt, nothing to publish, …
    REJECTED = "rejected"  # an admin said no
    FAILED = "failed"  # Telegram refused it after every attempt
    WITHDRAWN = "withdrawn"  # its news was withdrawn (/correct … delete): removed here too


#: a copy that is done with (nothing more is sent for it, except a withdrawal of a sent one)
COPY_FINAL_STATUSES = frozenset(
    {
        CopyStatus.UNCERTAIN.value,
        CopyStatus.SKIPPED.value,
        CopyStatus.REJECTED.value,
        CopyStatus.FAILED.value,
        CopyStatus.WITHDRAWN.value,
    }
)
