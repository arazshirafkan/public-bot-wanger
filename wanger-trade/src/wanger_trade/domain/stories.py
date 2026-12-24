"""Stories: reports of the same event, kept together, and what they disagree about.

Pure and deterministic (no AI, no embeddings). Sources write in different languages, so reports
are matched by WHAT they are about, not by their words: assets, institutions, economies, indicators
(config/stories.yaml, one id in every language), names, and the figures themselves.

Conservative on purpose: a wrong merge hides news, a missed merge only costs one more post. So
two reports never meet when they name different assets, institutions, economies, indicators or
months, when one is a forecast or a rumour and the other a fact, or when a price move has another
direction or another hour.

Also here: how many reports are really independent (one owner, one agency text or one quoted
outlet = one source), which figures and decisions two reports state differently, and what is new
enough for an update of a published story.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from wanger_trade.config.models import AppConfig, StoriesConfig, Subject
from wanger_trade.domain import quantities as q
from wanger_trade.domain.enums import EventType
from wanger_trade.domain.finance_guard import COMPARED, FORECAST, Fact, FinanceGuard, months_in
from wanger_trade.domain.finance_guard import MONTH_MAY as _MAY
from wanger_trade.domain.keywords import KeywordMatcher
from wanger_trade.domain.text import normalize_for_match, to_persian_digits, tokens

E = EventType
#: said twice, still not a fact
UNVERIFIABLE = frozenset({E.RUMOR, E.ANALYST_OPINION})
#: one speaker = one story
_BY_SPEAKER = frozenset({E.CENTRAL_BANK_SPEECH, E.ANALYST_OPINION, E.RUMOR})
_BY_DECISION = frozenset({E.RATE_DECISION, E.OPEC_SUPPLY})
#: what the event is and whom it concerns says which event it is, even without the AI's names
_IDENTIFIED = frozenset({E.RATE_DECISION, E.ECONOMIC_DATA, E.PRICE_MOVE, E.OPEC_SUPPLY})
#: a rounded figure is the same figure, except in data: 2.3% is not 2.25%
_EXACT = frozenset({E.RATE_DECISION, E.ECONOMIC_DATA})

_STOP_TEXT = """the a an of to in on at for and or but with from by as is are was were be been has
have had after before over than vs new says said say will would could may its their this that it
amid into up down percent pct"""
_STOP = frozenset(_STOP_TEXT.split())
_ANNUAL = re.compile(r"\by/y\b|year[ -]on[ -]year|year[ -]over[ -]year|annual|\bfrom a year|سالانه")
_MONTHLY = re.compile(
    r"\bm/m\b|month[ -]on[ -]month|month[ -]over[ -]month|monthly|on the month|ماهانه"
)
_QUARTERLY = re.compile(r"\bq/q\b|quarter[ -]on[ -]quarter|quarterly|on the quarter|فصلی")


# ------------------------------------------------------------------ what a report is about


class _Subjects:
    """Longest spelling first over ALL subjects of a kind: "core inflation" is not "inflation"."""

    def __init__(self, subjects: Sequence[Subject]) -> None:
        self._matcher = KeywordMatcher([w for s in subjects for w in (*s.en, *s.fa)])
        self._own = [(s.id, KeywordMatcher([*s.en, *s.fa])) for s in subjects]
        self._codes = [
            (s.id, re.compile(r"(?<![\w.])(?:" + "|".join(map(re.escape, s.codes)) + r")(?!\w)"))
            for s in subjects
            if s.codes
        ]

    def find(self, raw: str) -> set[str]:
        found = {sid for sid, code in self._codes if code.search(raw)}
        for hit in self._matcher.find(normalize_for_match(raw)):
            found |= {
                sid
                for sid, own in self._own
                if any(end - start == len(hit) for start, end in own.spans(hit))
            }
        return found


@dataclass(frozen=True, slots=True)
class Topic:
    """What matching compares. Stored with the story (``as_dict``)."""

    event: EventType
    assets: frozenset[str] = frozenset()
    institutions: frozenset[str] = frozenset()
    economies: frozenset[str] = frozenset()
    indicators: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()
    months: frozenset[int] = frozenset()
    words: frozenset[str] = frozenset()  # of the headline
    direction: str | None = None  # of the headline: up / down
    tentative: bool = False  # the headline expects, reports or guesses it

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": self.event.value,
            **{k: sorted(getattr(self, k)) for k in _SETS},
            "direction": self.direction,
            "tentative": self.tentative,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Topic:
        return cls(
            event=EventType(data["event"]),
            direction=data.get("direction"),
            tentative=bool(data.get("tentative")),
            **{k: frozenset(data.get(k) or ()) for k in _SETS},
        )


_SETS = ("assets", "institutions", "economies", "indicators", "names", "months", "words")


@dataclass(frozen=True, slots=True)
class KeyFact:
    """A figure of the report with what makes it comparable with another report's."""

    quantity: q.Quantity
    role: str | None
    kind: str | None  # level | change | None (not said)
    basis: str | None  # year | month | quarter
    moves: frozenset[str]
    assets: frozenset[str]


@dataclass(frozen=True, slots=True)
class Report:
    """One report, read for comparison."""

    source: str  # its name, for the reader
    owner_group: str
    reliability: int
    official: bool
    at: datetime
    text: str
    topic: Topic
    head: tuple[KeyFact, ...]  # of the headline (else of the first line with a figure)
    facts: tuple[KeyFact, ...]  # of the whole text
    decision: frozenset[str]
    denial: bool
    quoted: frozenset[str]

    @property
    def unverifiable(self) -> bool:
        return self.topic.tentative or self.topic.event in UNVERIFIABLE


class ReportReader:
    """Reads the source text of a report (never the AI's version of it)."""

    def __init__(self, config: AppConfig, finance: FinanceGuard) -> None:
        words = config.stories
        self._finance = finance
        self._economies = _Subjects(words.economies)
        self._institutions = _Subjects(words.institutions)
        self._indicators = _Subjects(words.indicators)
        self._outlets = _Subjects(words.quoted_outlets)
        self._economy_of = {s.id: s.economy for s in words.institutions if s.economy}
        self._institution_of = {g: s.id for s in words.institutions for g in s.owner_groups}
        self._outlet_of = {g: s.id for s in words.quoted_outlets for g in s.owner_groups}
        self._decisions = {
            "cut": KeywordMatcher(words.decisions.cut.all()),
            "raise": KeywordMatcher(words.decisions.raise_.all()),
            "hold": KeywordMatcher(words.decisions.hold.all()),
        }
        self._denial = KeywordMatcher(words.denial.all())
        self._hedges = KeywordMatcher(config.guard.hedges.all())

    def read(
        self,
        text: str,
        language: str,
        *,
        event: EventType,
        source: str,
        owner_group: str,
        reliability: int,
        official: bool,
        at: datetime,
        assets: Iterable[str] = (),
        names: Iterable[str] = (),
    ) -> Report:
        """``text``: the headline first. ``names``: spellings of the people, companies … in it."""
        title = text.split("\n", 1)[0]
        reading = self._finance.read(text, language)
        facts: list[KeyFact] = []
        per_line: list[int] = []
        index = 0
        for line in reading.lines:
            for position in range(len(line.quantities)):
                facts.append(_key_fact(reading.facts[index], line, position))
                index += 1
            per_line.append(len(line.quantities))
        head: list[KeyFact] = []
        start = 0
        for count in per_line:
            head = [f for f in facts[start : start + count] if _tells(f.quantity)]
            start += count
            if head:
                break

        institutions = self._institutions.find(title)
        own = self._institution_of.get(owner_group)
        if own is not None:
            institutions = institutions or {own}
        economies = self._economies.find(title) | self._economies_of(institutions)
        institutions = institutions or self._institutions.find(text)
        economies = economies or self._economies.find(text) | self._economies_of(institutions)
        indicators = self._indicators.find(title) or self._indicators.find(text)
        moves = self._finance.moves(title)
        plain = normalize_for_match(title)
        hedged = COMPARED.sub(" ", _MAY.sub(" ", plain))
        quoted = self._outlets.find(text)
        if owner_group in self._outlet_of:
            quoted.add(self._outlet_of[owner_group])
        topic = Topic(
            event=event,
            assets=frozenset(assets),
            institutions=frozenset(institutions),
            economies=frozenset(economies),
            indicators=frozenset(indicators),
            names=frozenset(self._names(names)),
            months=months_in(plain),
            words=frozenset(w for w in tokens(title) if len(w) >= 3 and w not in _STOP),
            direction=next(iter(moves)) if len(moves) == 1 else None,
            tentative=not official and bool(self._hedges.find(hedged)),
        )
        decision = frozenset(k for k, m in self._decisions.items() if m.find(plain))
        return Report(
            source=source,
            owner_group=owner_group,
            reliability=reliability,
            official=official,
            at=at,
            text=text,
            topic=topic,
            head=tuple(head),
            facts=tuple(facts),
            decision=decision if event in _BY_DECISION else frozenset(),
            denial=bool(self._denial.find(plain)),
            quoted=frozenset(quoted),
        )

    def _economies_of(self, institutions: Iterable[str]) -> set[str]:
        return {self._economy_of[i] for i in institutions if i in self._economy_of}

    def _names(self, names: Iterable[str]) -> set[str]:
        """Names that are not subjects already (the Fed must not count twice)."""
        keys = set()
        for name in names:
            key = normalize_for_match(name)
            known = self._institutions.find(name) | self._economies.find(name)
            if len(key) >= 3 and not known and not self._indicators.find(name):
                keys.add(key)
        return keys


def _tells(quantity: q.Quantity) -> bool:
    """Not a date or a count: it has a unit or a scale."""
    return quantity.critical or bool(quantity.exponent) or quantity.unit is not None


def _key_fact(fact: Fact, line: q.Line, position: int) -> KeyFact:
    number = fact.quantity
    before = line.quantities[position - 1].end if position else 0
    after = (
        line.quantities[position + 1].start
        if position + 1 < len(line.quantities)
        else len(line.text)
    )
    around = line.text[max(before, number.start - 40) : min(after, number.end + 40)]
    basis = next(
        (
            name
            for name, words in (("year", _ANNUAL), ("month", _MONTHLY), ("quarter", _QUARTERLY))
            if words.search(around)
        ),
        None,
    )
    kind = "level" if fact.level else ("change" if fact.moves else None)
    return KeyFact(number, fact.role, kind, basis, fact.moves, fact.assets)


# ------------------------------------------------------------------ the same event?


@dataclass(frozen=True, slots=True)
class StoryView:
    story_id: int
    topic: Topic
    at: datetime  # the time of its latest report
    head: tuple[KeyFact, ...] = ()
    facts: tuple[KeyFact, ...] = ()


def jaccard(a: frozenset[str] | set[str], b: frozenset[str] | set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _apart[T](a: frozenset[T], b: frozenset[T]) -> bool:
    return bool(a) and bool(b) and not a & b


def _different(new: Topic, old: Topic) -> bool:
    """They cannot be one event, whatever else they share."""
    if new.event is not old.event or new.tentative != old.tentative:
        return True
    if _apart(new.assets, old.assets) or _apart(new.economies, old.economies):
        return True
    if new.event is E.ECONOMIC_DATA:
        # an indicator the story does not have is news of its own
        if new.indicators and old.indicators and not new.indicators <= old.indicators:
            return True
        # "Spain's GDP outpaces the euro area" is not the euro area's GDP
        if new.economies and old.economies and new.economies != old.economies:
            return True
    elif _apart(new.institutions, old.institutions):
        return True
    if new.event is E.PRICE_MOVE and (
        new.direction is None or old.direction is None or new.direction != old.direction
    ):
        return True
    return _apart(new.months, old.months)


def _shares_figure(report: Report, story: StoryView) -> bool:
    def meets(a: Sequence[KeyFact], b: Sequence[KeyFact]) -> bool:
        return any(
            _tells(x.quantity)
            and x.quantity.same_unit(y.quantity)
            and x.quantity.same_value(y.quantity)
            for x in a
            for y in b
        )

    return meets(report.head, story.facts) or meets(report.facts, story.head)


def strength(report: Report, story: StoryView, cfg: StoriesConfig, *, named: bool) -> float | None:
    """How surely the report belongs to the story; None = another event. ``named=False``: before
    the AI, when the companies and people of the report are not known yet."""
    new, old = report.topic, story.topic
    hours = cfg.price_move_window_hours if new.event is E.PRICE_MOVE else cfg.window_hours
    if abs(report.at - story.at) > timedelta(hours=hours) or _different(new, old):
        return None
    if not named and new.event not in _IDENTIFIED:
        return None
    similar = jaccard(new.words, old.words)
    figure = _shares_figure(report, story)
    names = len(new.names & old.names)
    if new.event not in _IDENTIFIED and _apart(new.names, old.names) and not figure:
        return None  # the SEC sues one firm, the SEC sues another
    institutions = len(new.institutions & old.institutions)
    subjects = len(new.assets & old.assets) + institutions + names
    economy = bool(new.economies & old.economies)
    very_similar = similar >= cfg.min_title_jaccard
    alike = similar >= cfg.min_title_jaccard_with_subject

    if new.event is E.RATE_DECISION:
        ok = bool(institutions) or (economy and (alike or figure))
    elif new.event is E.ECONOMIC_DATA:
        ok = bool(new.indicators & old.indicators) and (economy or figure)
    elif new.event is E.PRICE_MOVE:
        ok = bool(new.assets & old.assets)
    elif new.event is E.OPEC_SUPPLY:
        same_assets = bool(new.assets) and new.assets == old.assets
        ok = bool(institutions) and (figure or alike or same_assets)
    elif new.event in _BY_SPEAKER:
        ok = (names >= 1 and (alike or figure)) or (very_similar and subjects >= 1)
    elif new.event is E.OTHER:
        ok = subjects >= 1 and (very_similar or (alike and figure))
    else:
        ok = (subjects >= 1 and (alike or figure)) or subjects >= 3
    if not ok:
        return None
    return subjects + len(new.indicators & old.indicators) + economy + figure + 2 * similar


def best_story(
    report: Report, stories: Iterable[StoryView], cfg: StoriesConfig, *, named: bool = True
) -> int | None:
    found: tuple[float, int] | None = None
    for story in stories:
        value = strength(report, story, cfg, named=named)
        if value is not None and (found is None or value > found[0]):
            found = (value, story.story_id)
    return found[1] if found else None


# ------------------------------------------------------------------ independent sources


def independent(reports: Sequence[Report], cfg: StoriesConfig) -> int:
    """One owner, nearly the same text, or the same quoted outlet = one source."""
    parent = list(range(len(reports)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    words = [frozenset(tokens(r.text)) for r in reports]
    for i, a in enumerate(reports):
        for j in range(i + 1, len(reports)):
            b = reports[j]
            if (
                a.owner_group == b.owner_group
                or a.quoted & b.quoted
                or jaccard(words[i], words[j]) >= cfg.syndication_min_jaccard
            ):
                parent[find(i)] = find(j)
    return max(1, len({find(i) for i in range(len(reports))}))


# ------------------------------------------------------------------ what they disagree about


@dataclass(frozen=True, slots=True)
class Contradiction:
    field: str  # figure | forecast | previous | decision | denial
    a_source: str
    a_value: str
    b_source: str
    b_value: str

    def as_dict(self) -> dict[str, str]:
        return {
            "field": self.field,
            "a_source": self.a_source,
            "a_value": self.a_value,
            "b_source": self.b_source,
            "b_value": self.b_value,
        }


DECISION_FA = {"cut": "کاهش", "raise": "افزایش", "hold": "بدون تغییر"}
_UNIT_FA = {
    q.PERCENT: "درصد", q.POINTS: "واحد درصد", q.BPS: "واحد پایه", "USD": "دلار", "EUR": "یورو",
    "GBP": "پوند", "JPY": "ین", "CNY": "یوان", "CHF": "فرانک", "BTC": "بیت‌کوین", "ETH": "اتریوم",
    "USDT": "تتر", "AUD": "دلار استرالیا", "CAD": "دلار کانادا", "NZD": "دلار نیوزیلند",
    "KRW": "وون", "INR": "روپیه", "TRY": "لیر", "RUB": "روبل", "AED": "درهم", "IRR": "ریال",
    "TOMAN": "تومان", "barrel": "بشکه", "ounce": "اونس", "tonne": "تن", "point": "واحد",
}  # fmt: skip
_SCALE_FA = {12: "تریلیون", 9: "میلیارد", 6: "میلیون", 3: "هزار"}


def quantity_fa(number: q.Quantity, *, falling: bool = False) -> str:
    """The figure as the source gave it, in Persian («۴۰ میلیون دلار»). Never converted."""
    value = to_persian_digits(format(number.mantissa, "f")).replace(".", "٫")
    sign = "-" if number.sign < 0 else ""
    scale = _SCALE_FA.get(number.exponent)
    if scale is None and number.exponent:
        value = to_persian_digits(format(max(number.values), "f"))
    parts = [sign + value, scale or "", _UNIT_FA.get(number.unit or "", number.unit or "")]
    return " ".join(p for p in parts if p) + (" کاهش" if falling and not sign else "")


class Comparer:
    def __init__(self, cfg: StoriesConfig) -> None:
        self._cfg = cfg

    def compare(self, a: Report, b: Report, market: str | None) -> list[Contradiction]:
        """What the two reports state differently. Both values are kept; no side is picked."""
        found = [
            c
            for c in (
                self._figure(a, b, market, None),
                self._figure(a, b, market, "forecast"),
                self._figure(a, b, market, "previous"),
                self._decision(a, b),
            )
            if c is not None
        ]
        if a.denial != b.denial:
            values = ("تکذیب", "گزارش") if a.denial else ("گزارش", "تکذیب")
            found.append(Contradiction("denial", a.source, values[0], b.source, values[1]))
        return found

    @staticmethod
    def _decision(a: Report, b: Report) -> Contradiction | None:
        if not _apart(a.decision, b.decision):
            return None

        def text(report: Report) -> str:
            return "، ".join(DECISION_FA[d] for d in sorted(report.decision))

        return Contradiction("decision", a.source, text(a), b.source, text(b))

    def _figure(
        self, a: Report, b: Report, market: str | None, role: str | None
    ) -> Contradiction | None:
        event = a.topic.event
        moving = event is E.PRICE_MOVE
        if moving and abs(a.at - b.at) > timedelta(minutes=self._cfg.price_compare_minutes):
            return None  # the price moved on between the two reports
        mine = [f for f in (a.head if role is None else a.facts) if self._counts(f, role)]
        theirs = [f for f in (b.head if role is None else b.facts) if self._counts(f, role)]
        pairs = [(x, y) for x in mine for y in theirs if _comparable(x, y)]
        if not pairs or any(self._agree(x, y, event, market) for x, y in pairs):
            return None
        for x, y in pairs:
            if self._mentioned(x, b, role, event, market) or self._mentioned(
                y, a, role, event, market
            ):
                continue
            signs = x.moves != y.moves
            return Contradiction(
                role or "figure",
                a.source,
                quantity_fa(x.quantity, falling=signs and x.moves == {"down"}),
                b.source,
                quantity_fa(y.quantity, falling=signs and y.moves == {"down"}),
            )
        return None

    @staticmethod
    def _counts(fact: KeyFact, role: str | None) -> bool:
        return fact.role == role and _tells(fact.quantity)

    def _mentioned(
        self, fact: KeyFact, other: Report, role: str | None, event: EventType, market: str | None
    ) -> bool:
        return any(
            f.role == role and _comparable(fact, f) and self._agree(fact, f, event, market)
            for f in other.facts
        )

    def _agree(self, x: KeyFact, y: KeyFact, event: EventType, market: str | None) -> bool:
        a, b = x.quantity, y.quantity
        changes = "level" not in (x.kind, y.kind)
        if changes and _apart(x.moves, y.moves):
            return False  # +0.2% and -0.2%
        if a.same_value(b):
            return True
        if event in _EXACT:
            return False
        if any(rounds_to(m, n) for m in a.values for n in b.values):
            return True
        if event is not E.PRICE_MOVE:
            return False
        gap = abs(max(a.values) - max(b.values))
        if a.unit == q.PERCENT and changes:
            allowed = self._cfg.price_change_tolerance_points
            return gap <= Decimal(str(allowed.get(market or "", self._cfg.default_tolerance)))
        allowed = self._cfg.price_level_tolerance_percent
        limit = Decimal(str(allowed.get(market or "", self._cfg.default_tolerance)))
        return gap * 100 <= limit * max(*a.values, *b.values)


def _comparable(x: KeyFact, y: KeyFact) -> bool:
    if not x.quantity.same_unit(y.quantity) or _apart(x.assets, y.assets):
        return False
    if x.basis and y.basis and x.basis != y.basis:
        return False  # 0.3% on the month, 2.7% on the year
    return x.kind is None or y.kind is None or x.kind == y.kind


def rounds_to(a: Decimal, b: Decimal) -> bool:
    """1.19 billion and "1.2 billion" are one figure (the shorter one is the other, rounded)."""
    if a == b:
        return True
    long, short = sorted((a, b), key=lambda v: len(v.normalize().as_tuple().digits), reverse=True)
    exponent = short.normalize().as_tuple().exponent
    assert isinstance(exponent, int)
    return long.quantize(Decimal(1).scaleb(exponent), rounding=ROUND_HALF_UP) == short


def bigger_move(new: Report, old: Report, step: float) -> bool:
    """The same price move went on by at least ``step`` percent: worth an update."""

    def size(report: Report) -> Decimal | None:
        values = [
            max(f.quantity.values)
            for f in report.head
            if f.quantity.unit == q.PERCENT and f.kind != "level" and f.role != FORECAST
        ]
        return max(values) if values else None

    a, b = size(new), size(old)
    return a is not None and b is not None and a - b >= Decimal(str(step))


# ------------------------------------------------------------------ claims

REPORTED, CONFIRMED, DENIED, UNVERIFIED = "reported", "confirmed", "denied", "unverified"
CLAIM_FA = {
    REPORTED: "گزارش‌شده",
    CONFIRMED: "تأییدشده",
    DENIED: "تکذیب‌شده",
    UNVERIFIED: "بدون شاهد",
}


def supports(evidence: Report, other: Report) -> bool:
    """Does another report (in any language) say what the evidence sentence says? Every figure of
    it must be there with the same role and direction; a sentence without figures is never
    called supported."""
    mine = [f for f in evidence.facts if _tells(f.quantity)]
    if not mine or _different_subjects(evidence.topic, other.topic):
        return False
    return all(
        any(
            f.role == g.role
            and f.quantity.same_unit(g.quantity)
            and f.quantity.same_value(g.quantity)
            and not ("level" not in (f.kind, g.kind) and _apart(f.moves, g.moves))
            for g in other.facts
        )
        for f in mine
    )


def _different_subjects(a: Topic, b: Topic) -> bool:
    return any(
        _apart(getattr(a, kind), getattr(b, kind)) for kind in ("assets", "economies", "indicators")
    )


def claim_status(origins: int, *, denied: bool, has_evidence: bool, unverifiable: bool) -> str:
    if denied:
        return DENIED
    if not has_evidence:
        return UNVERIFIED
    return CONFIRMED if origins >= 2 and not unverifiable else REPORTED
