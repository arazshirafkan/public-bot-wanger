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


class JobKind(StrEnum):
    PROCESS = "process"
    PUBLISH = "publish"
    EDIT = "edit"


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"  # will be retried (run_after)
    DEAD = "dead"  # dead letter: visible to admins (/failed), never retried automatically


class Verification(StrEnum):
    """The «📌 وضعیت» line (spec §5), only in REWRITE / SUMMARIZE / SMART."""

    OFFICIAL = "official"
    CONFIRMED = "confirmed"
    REPORTED = "reported"
    RUMOR = "rumor"
    UNVERIFIED = "unverified"

    @property
    def label_fa(self) -> str:
        return {
            Verification.OFFICIAL: "رسمی",
            Verification.CONFIRMED: "تأییدشده",
            Verification.REPORTED: "گزارش",
            Verification.RUMOR: "شایعه",
            Verification.UNVERIFIED: "تأییدنشده",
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
