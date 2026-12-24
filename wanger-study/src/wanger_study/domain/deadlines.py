"""Deadlines read from the source's own words. Deterministic, no AI, nothing completed or guessed.

1. Find every date (month names of the sources' languages, ISO, numeric).
2. Decide what each date is, from the words of its own sentence: the nearest cue BEFORE it wins
   ("deadline", "opens", "starts", "results"), else a cue right after it ("5 May is the deadline").
   "until / by 5 May" is a deadline only in a sentence about applying. Of a range ("4 August to
   7 October") only the end can be a deadline.
3. Read the time and the zone written next to it.

No year, no day, two possible readings (03/04/2027), an impossible date, or a deadline in a form
that cannot be read: the state says so and the owner decides. A date nobody gave a role to is
reported (``unassigned``), so a text with a date never claims "not stated in the source".
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from wanger_study.config.models import DeadlinesFile, Words, words
from wanger_study.core.text import to_ascii_digits
from wanger_study.domain.enums import UNCLEAR_DEADLINES, DeadlineStatus
from wanger_study.domain.sentences import Span, split_spans

#: the first place on earth where a day ends, and the one where it starts to end
_EARLIEST_ZONE = timezone(timedelta(hours=14))
_LATEST_ZONE = timezone(timedelta(hours=-12))
_FOLD = str.maketrans(
    {"آ": "ا", "أ": "ا", "ي": "ی", "ك": "ک", "ۀ": "ه", "\u200c": " ", "\u00a0": " "}
)

_TIME = re.compile(
    r"(?<![\d.:/-])(?:"
    r"(?P<h>\d{1,2})[:h](?P<m>\d{2})(?::\d{2})?\s*(?P<ap>[ap]\.?m\b\.?)?"
    r"|(?P<h3>\d{1,2})\.(?P<m3>\d{2})\s*(?P<ap3>[ap]\.?m\b\.?|uhr\b|hrs\b)"
    r"|\b(?:ore|um)\s+(?P<h4>\d{1,2})[.:](?P<m4>\d{2})\b"
    r"|(?P<h2>\d{1,2})\s*(?P<ap2>[ap]\.?m\b\.?|uhr\b)"
    r"|(?P<word>noon|midday|midnight)\b"
    r")",
    re.IGNORECASE,
)
_OFFSET = re.compile(r"\b(?:UTC|GMT)\s*(?P<sign>[+\u2212–-])\s*(?P<h>\d{1,2})(?::?(?P<m>\d{2}))?\b")
_DATE_LIKE = re.compile(r"\d{1,4}\s?[./-]\s?\d{1,2}|\b1[34]\d\d\b")
_RANGE = re.compile(
    r"^\s*(?:[-–—]|to|until|till|through|and|bis(?:\s+zum)?|al|tot|تا)\s*(?:the\s+)?$",
    re.IGNORECASE,
)
_LABEL = re.compile(r"^\s*[,:]?\s*\(([^()\n]{2,40})\)")
#: "ژانویهٔ ۲۰۲۷": the hamza of the Persian ezafe is a combining mark
_MARKS = "[\u064b-\u065f]*"
_NEGATED = re.compile(r"\b(?:not|no longer|never)\b[^.]{0,20}$", re.IGNORECASE)
#: characters around a date where its time and zone may stand
_BEFORE, _AFTER, _CUE_AFTER = 40, 45, 45


@dataclass(frozen=True, slots=True)
class Deadline:
    status: DeadlineStatus
    raw: str  # the source's words, verbatim
    context: str = ""  # the sentence they stand in
    year: int | None = None
    month: int | None = None
    day: int | None = None
    at_time: time | None = None
    time_text: str | None = None  # as written ("11:59 pm", "midnight")
    tz_text: str | None = None  # as written ("GMT", "local time")
    utc_offset: int | None = None  # minutes, only when the zone has one meaning
    label: str | None = None  # "(Summer/Fall)"

    @property
    def date(self) -> date | None:
        if self.status is not DeadlineStatus.EXACT:
            return None
        assert self.year is not None
        assert self.month is not None
        assert self.day is not None
        return date(self.year, self.month, self.day)

    def _zone(self, default: tzinfo) -> tzinfo:
        if self.utc_offset is None:
            return default
        return timezone(timedelta(minutes=self.utc_offset))

    @property
    def at_utc(self) -> datetime | None:
        """The exact moment, only when date, time and zone are all stated and clear."""
        if self.date is None or self.at_time is None or self.utc_offset is None:
            return None
        return datetime.combine(self.date, self.at_time, self._zone(UTC)).astimezone(UTC)

    def _end(self, default: tzinfo, midnight_starts_day: bool) -> datetime | None:
        if self.date is None:
            return None
        zone = self._zone(default)
        if self.at_time is not None:
            return datetime.combine(self.date, self.at_time, zone).astimezone(UTC)
        start = datetime.combine(self.date, time(0), zone)
        if self.time_text is not None and midnight_starts_day:
            return start.astimezone(UTC)
        return (start + timedelta(days=1)).astimezone(UTC)

    def surely_open(self, now: datetime) -> bool:
        """Open under every reading of a missing time or zone: only this may be published."""
        end = self._end(_EARLIEST_ZONE, midnight_starts_day=True)
        return end is not None and now < end

    def surely_over(self, now: datetime) -> bool:
        end = self._end(_LATEST_ZONE, midnight_starts_day=False)
        return end is not None and now >= end

    def days_left(self, now: datetime) -> int | None:
        """Whole days from today (in the deadline's own zone, else UTC) to its date."""
        if self.date is None:
            return None
        return (self.date - now.astimezone(self._zone(UTC)).date()).days

    @property
    def signature(self) -> str:
        """What makes it another deadline: used to notice that a source changed it."""
        parts = (self.status.value, self.year, self.month, self.day, self.at_time, self.utc_offset)
        if self.status is DeadlineStatus.UNREADABLE:
            return f"{self.status.value}|{self.raw.casefold()}"
        return "|".join("" if p is None else str(p) for p in parts)


@dataclass(frozen=True, slots=True)
class DeadlineSet:
    items: list[Deadline] = field(default_factory=list)
    #: dates whose role the text does not make clear, verbatim
    unassigned: list[str] = field(default_factory=list)

    @property
    def rolling(self) -> bool:
        return any(d.status is DeadlineStatus.ROLLING for d in self.items)

    @property
    def unclear(self) -> list[Deadline]:
        return [d for d in self.items if d.status in UNCLEAR_DEADLINES]

    @property
    def exact(self) -> list[Deadline]:
        found = [d for d in self.items if d.status is DeadlineStatus.EXACT]
        return sorted(found, key=lambda d: (d.date or date.max, d.at_time or time.max))

    def open(self, now: datetime) -> list[Deadline]:
        return [d for d in self.exact if d.surely_open(now)]

    def expired(self, now: datetime) -> bool:
        """Every deadline has (or may have) passed. Never true while something is unclear."""
        if self.unclear or self.rolling or not self.exact:
            return False
        return not self.open(now)

    @property
    def signature(self) -> str:
        return ";".join(sorted({d.signature for d in self.items}))


@dataclass(frozen=True, slots=True)
class DateMention:
    """Any date in a text, whatever it is for (the guard compares these)."""

    start: int
    end: int
    raw: str
    clear: bool  # one reading; the year may be missing
    year: int | None
    month: int | None
    day: int | None


@dataclass(frozen=True, slots=True)
class _Found:
    start: int
    end: int
    status: DeadlineStatus
    year: int | None
    month: int | None
    day: int | None


def _alternation(items: Iterable[str]) -> str:
    """Longest first; ``*`` matches any ending; spaces match any run of spaces."""
    patterns = []
    for raw in sorted({i.translate(_FOLD) for i in items}, key=len, reverse=True):
        body = re.escape(raw.rstrip("*")).replace(r"\ ", r"\s+")
        patterns.append(body + (r"\w*" if raw.endswith("*") else ""))
    return "|".join(patterns)


def _matcher(groups: Words | Iterable[str], flags: int = re.IGNORECASE) -> re.Pattern[str]:
    items = words(groups) if isinstance(groups, dict) else list(groups)
    return re.compile(rf"(?<!\w)(?:{_alternation(items)})(?!\w)", flags)


class DeadlineReader:
    def __init__(self, cfg: DeadlinesFile) -> None:
        self._months = {
            name.translate(_FOLD).casefold(): number
            for number, names in enumerate(cfg.months, start=1)
            for name in names
        }
        month = rf"(?P<mon>{_alternation(self._months)})(?!\w)\.?{_MARKS}"
        day = r"(?P<d>\d{1,2})(?:\s?(?:st|nd|rd|th)\b|[.º])?(?!\d)"
        year = r"(?P<y>20\d\d)(?!\d)"
        flags = re.IGNORECASE
        self._patterns: list[tuple[str, re.Pattern[str]]] = [
            (
                "iso",
                re.compile(rf"(?<![\d./-]){year}([./-])(?P<m>\d{{1,2}})\2(?P<d>\d{{1,2}})(?!\d)"),
            ),
            (
                "numeric",
                re.compile(
                    r"(?<![\d./-])(?P<a>\d{1,2})([./-])(?P<b>\d{1,2})\2(?P<y>20\d\d|\d\d)"
                    r"(?!\d|[./-]\d)"
                ),
            ),
            (
                "named",
                re.compile(
                    rf"(?<![\w./]){day}\s*(?:of\s+|de\s+|di\s+)?{month}(?:,?\s*(?:de\s+)?{year})?",
                    flags,
                ),
            ),
            ("named", re.compile(rf"(?<!\w){month}\s*(?:the\s+)?{day}(?:,?\s+{year})?", flags)),
            ("month", re.compile(rf"(?<!\w){month},?\s+{year}", flags)),
        ]
        self._strong = _matcher(cfg.deadline_cues)
        self._weak = _matcher(cfg.weak_cues)
        self._application = _matcher(cfg.application_words)
        self._opening = _matcher(cfg.opening_cues)
        self._event = _matcher(cfg.event_cues)
        self._rolling = _matcher(cfg.rolling_phrases)
        self._relative = _matcher(cfg.relative_words)
        self._zones = {name.casefold(): value for name, value in cfg.timezones.items()}
        names = [*cfg.timezones, *cfg.unclear_timezones]
        codes = [n for n in names if " " not in n]
        phrases = [n for n in names if " " in n]
        self._zone_code = _matcher(codes, 0)  # "ET", never "et"
        self._zone_phrase = _matcher(phrases)

    # ------------------------------------------------------------------------- public
    def read(self, *parts: str) -> DeadlineSet:
        """Every deadline of the parts (headline, text), repeated ones once."""
        items: list[Deadline] = []
        unassigned: dict[str, None] = {}
        for part in parts:
            found, loose = self._read_text(part)
            for item in found:
                _merge(items, item)
            unassigned.update(dict.fromkeys(loose))
        return DeadlineSet(items, list(unassigned))

    def mentions(self, text: str) -> list[DateMention]:
        """Every date of a text with its position, without deciding what it is."""
        folded = to_ascii_digits(text).translate(_FOLD)
        clear = (DeadlineStatus.EXACT, DeadlineStatus.NO_YEAR, DeadlineStatus.NO_DAY)
        return [
            DateMention(
                d.start, d.end, text[d.start : d.end], d.status in clear, d.year, d.month, d.day
            )
            for d in self._dates(folded)
            # «۳ می‌شود»: a verb, not the month of May
            if not (text[: d.end].endswith("می") and text[d.end : d.end + 1] == "\u200c")
        ]

    def names_month(self, text: str, month: int) -> bool:
        """The text names this month, with or without a day."""
        folded = to_ascii_digits(text).translate(_FOLD).casefold()
        names = [name for name, number in self._months.items() if number == month]
        return re.search(rf"(?<!\w)(?:{_alternation(names)})(?!\w)", folded) is not None

    # ------------------------------------------------------------------------- dates
    def _dates(self, text: str) -> list[_Found]:
        found: list[_Found] = []
        for kind, pattern in self._patterns:
            for match in pattern.finditer(text):
                if any(f.start < match.end() and match.start() < f.end for f in found):
                    continue
                if match.groupdict().get("mon") == "may":  # "you may 2 …": the month is "May"
                    continue
                found.append(self._interpret(kind, match))
        return sorted(found, key=lambda f: f.start)

    def _interpret(self, kind: str, match: re.Match[str]) -> _Found:
        groups = match.groupdict()
        start, end = match.span()
        year = int(groups["y"]) if groups.get("y") else None
        if kind == "numeric":
            a, b = int(groups["a"]), int(groups["b"])
            if len(groups["y"]) == 2 or (a <= 12 and b <= 12 and a != b):
                return _Found(start, end, DeadlineStatus.AMBIGUOUS, None, None, None)
            day, month = (b, a) if b > 12 else (a, b)
        elif kind == "iso":
            day, month = int(groups["d"]), int(groups["m"])
        else:
            month = self._months[groups["mon"].casefold()]
            if kind == "month":
                return _Found(start, end, DeadlineStatus.NO_DAY, year, month, None)
            day = int(groups["d"])
        try:
            date(year or 2024, month, day)  # 2024: a leap year, 29 February is possible
        except ValueError:
            return _Found(start, end, DeadlineStatus.INVALID, year, month, day)
        status = DeadlineStatus.EXACT if year else DeadlineStatus.NO_YEAR
        return _Found(start, end, status, year, month, day)

    # ------------------------------------------------------------------------- roles
    def _read_text(self, original: str) -> tuple[list[Deadline], list[str]]:
        text = to_ascii_digits(original).translate(_FOLD)  # same length: positions stay valid
        dates = self._dates(text)
        items: list[Deadline] = []
        loose: list[str] = []
        header = False  # "Deadlines:" on a line of its own names the dates of the next lines
        for start, end in split_spans(text, [(d.start, d.end) for d in dates]):
            sentence = text[start:end]
            context = original[start:end].strip()[:500]
            own = [d for d in dates if start <= d.start < end]
            roles = self._roles(sentence, start, own)
            strong = list(self._strong.finditer(sentence))
            for index, (item, role) in enumerate(zip(own, roles, strict=True)):
                if role is None and header:
                    role = "deadline"
                if role == "deadline":
                    left = own[index - 1].end if index else start
                    right = own[index + 1].start if index + 1 < len(own) else end
                    items.append(self._build(original, text, item, left, right, context))
                elif role is None:
                    loose.append(original[item.start : item.end])
            rolling = self._rolling.search(sentence)
            if rolling and not _NEGATED.search(sentence[: rolling.start()]):
                raw = original[start + rolling.start() : start + rolling.end()]
                items.append(Deadline(DeadlineStatus.ROLLING, raw, context))
            elif strong and not own and self._names_unread_date(sentence, strong[-1].end()):
                items.append(Deadline(DeadlineStatus.UNREADABLE, context[:200], context))
            if own:
                header = header or (bool(strong) and sentence.rstrip().endswith(":"))
            else:
                closed = sentence.rstrip().endswith((".", "!", "?", "؟"))
                header = bool(strong) and len(sentence) <= 80 and not closed
        return items, loose

    def _names_unread_date(self, sentence: str, after: int) -> bool:
        rest = sentence[after : after + 60]
        return bool(_DATE_LIKE.search(rest) or self._relative.search(rest))

    def _roles(self, sentence: str, offset: int, own: Sequence[_Found]) -> list[str | None]:
        """deadline | other | None (the text does not say) for each date of one sentence."""
        if not own:
            return []
        applying = bool(self._application.search(sentence))
        strong = [m.span() for m in self._strong.finditer(sentence)]
        events = [m.span() for m in self._event.finditer(sentence)]
        openings = [m.span() for m in self._opening.finditer(sentence)]
        cues: list[tuple[Span, str]] = [(span, "deadline") for span in strong]
        cues += [(span, "other") for span in [*events, *openings] if not _inside(span, strong)]
        for match in self._weak.finditer(sentence):
            span = match.span()
            if _inside(span, strong):
                continue
            # "notified by 5 May": the event right before the preposition decides
            event = any(0 <= span[0] - e[1] <= 25 for e in events)
            if event or applying:
                cues.append((span, "other" if event else "deadline"))
        cues.sort()
        roles: list[str | None] = []
        for item in own:
            a, b = item.start - offset, item.end - offset
            before = [kind for span, kind in cues if span[1] <= a]
            after = [kind for span, kind in cues if 0 <= span[0] - b <= _CUE_AFTER]
            roles.append(before[-1] if before else after[0] if after else None)
        for i in range(len(own) - 1):  # a range: only its end can be the deadline
            a, b = own[i].end - offset, own[i + 1].start - offset
            between = sentence[a:b]
            if not _RANGE.match(between):
                continue
            lead = sentence[: own[i].start - offset]
            if between.strip().lower() == "and" and not re.search(r"\bbetween\s*$", lead, re.I):
                continue  # "1 May 2027 and 1 June 2027": two dates, not a range
            ranged = bool(strong) or bool(openings) or applying
            roles[i] = "other"
            roles[i + 1] = "deadline" if ranged else "other"
        return roles

    # ------------------------------------------------------------------------- time and zone
    def _build(
        self, original: str, text: str, item: _Found, left: int, right: int, context: str
    ) -> Deadline:
        before = (max(left, item.start - _BEFORE), item.start)
        after = (item.end, min(right, item.end + _AFTER))
        clock: re.Match[str] | None = None
        window = after
        for candidate in (after, before):
            matches = list(_TIME.finditer(text, *candidate))
            if matches:
                clock, window = matches[0 if candidate is after else -1], candidate
                break
        zone_text, offset = self._zone(text, window, clock, item)
        label = _LABEL.match(text[item.end : right])
        label_text = original[item.end : right][slice(*label.span(1))] if label else None
        if label_text and (zone_text or (clock and clock.start() >= item.end)):
            label_text = None  # the bracket holds the time or the zone
        return Deadline(
            status=item.status,
            raw=original[item.start : item.end],
            context=context,
            year=item.year,
            month=item.month,
            day=item.day,
            at_time=_clock_time(clock),
            time_text=original[clock.start() : clock.end()].strip() if clock else None,
            tz_text=zone_text,
            utc_offset=offset,
            label=label_text,
        )

    def _zone(
        self, text: str, window: Span, clock: re.Match[str] | None, item: _Found
    ) -> tuple[str | None, int | None]:
        start, end = window
        if clock is not None:
            start, end = clock.end(), max(end, min(len(text), clock.end() + 30))
        shifted = _OFFSET.search(text, start, end)
        if shifted:
            minutes = int(shifted["h"]) * 60 + int(shifted["m"] or 0)
            if minutes > 14 * 60:
                return shifted.group(0), None
            return shifted.group(0), minutes if shifted["sign"] == "+" else -minutes
        match = self._zone_phrase.search(text, start, end) or self._zone_code.search(
            text, start, end
        )
        if match is None:
            return None, None
        value = self._zones.get(match.group(0).casefold())
        if isinstance(value, str):
            if item.status is not DeadlineStatus.EXACT:
                return match.group(0), None
            assert item.year is not None
            assert item.month is not None
            assert item.day is not None
            moment = datetime(
                item.year, item.month, item.day, 12, tzinfo=ZoneInfo(value)
            ).utcoffset()
            return match.group(0), int((moment or timedelta(0)).total_seconds() // 60)
        return match.group(0), value


def _inside(span: Span, others: Iterable[Span]) -> bool:
    return any(a <= span[0] and span[1] <= b for a, b in others)


def _clock_time(match: re.Match[str] | None) -> time | None:
    """None for "midnight" (which side of the day?) and for impossible times."""
    if match is None:
        return None
    word = (match["word"] or "").lower()
    if word:
        return None if word == "midnight" else time(12)
    hour = int(match["h"] or match["h2"] or match["h3"] or match["h4"])
    minute = int(match["m"] or match["m3"] or match["m4"] or 0)
    half = (match["ap"] or match["ap2"] or match["ap3"] or "").lower().replace(".", "")
    if half in ("am", "pm"):
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def clock_times(text: str) -> tuple[set[time], list[Span]]:
    """The times a text names and where they stand ("5 pm", "23:59", "noon")."""
    times: set[time] = set()
    spans: list[Span] = []
    for match in _TIME.finditer(to_ascii_digits(text).translate(_FOLD)):
        moment = _clock_time(match)
        if moment is not None:
            times.add(moment)
            spans.append(match.span())
    return times, spans


def _merge(items: list[Deadline], new: Deadline) -> None:
    """The headline and the text repeat one deadline: keep the version that says more."""
    for index, old in enumerate(items):
        if old.status is not new.status:
            continue
        if old.status is DeadlineStatus.ROLLING:
            return
        if old.status in (DeadlineStatus.UNREADABLE, DeadlineStatus.AMBIGUOUS):
            if old.raw.casefold() == new.raw.casefold():
                return
            continue
        if (old.year, old.month, old.day) != (new.year, new.month, new.day):
            continue
        if old.time_text and new.time_text and old.at_time != new.at_time:
            continue  # two different times for one day: keep both
        richer = replace(
            old,
            at_time=old.at_time or new.at_time,
            time_text=old.time_text or new.time_text,
            tz_text=old.tz_text or new.tz_text,
            utc_offset=old.utc_offset if old.tz_text else new.utc_offset,
            label=old.label or new.label,
        )
        items[index] = richer
        return
    items.append(new)
