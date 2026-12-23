"""The financial guard: what a careful editor checks before a market post goes out. Deterministic,
no AI. Compares the Persian draft with the source text, figure by figure:

- every number exists in the source with the same scale and unit (% is not a basis point);
- rise/fall, profit/loss, inflow/outflow, buy/sell are not swapped, a minus is not lost;
- actual, forecast and previous are not mixed up, a forecast is not told as a fact;
- the assets are those of the source, and a figure stays with its own asset;
- a cause is written only when the source states it; uncertainty is kept;
- no wording of a signal, a promise of profit, an advert or an accusation of its own.

It reads words, not meaning: a doubtful case costs a rewrite and then a human's look. The word
lists are in config/guard.yaml and config/editorial.yaml.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from wanger_trade.config.models import AppConfig, KeywordSet
from wanger_trade.domain import quantities as q
from wanger_trade.domain.enums import EventType
from wanger_trade.domain.guard import GuardReport, window_similarity
from wanger_trade.domain.keywords import KeywordMatcher
from wanger_trade.domain.markets import MarketClassifier
from wanger_trade.domain.summary import SummaryDraft
from wanger_trade.domain.text import normalize_for_match

FORECAST, PREVIOUS = "forecast", "previous"
#: the event types whose post carries the "actual | forecast | previous" line
FIGURE_EVENTS = frozenset({EventType.ECONOMIC_DATA.value, EventType.RATE_DECISION.value})

_CLAUSE = re.compile(
    r"[.!?؟;؛:،()](?=\s|$)|(?<=\s)[(]|[,\n](?=\s|$)"
    r"|\s(?:while|whereas|but|although|as|and|و|اما|ولی|که|در حالی که)\s"
)
_SENTENCE = re.compile(r"[.!?؟](?=\s|$)")
#: "fell to 2.1%": a level, not the size of the move
_LEVEL = re.compile(
    r"(?:\b(?:to|at|from|near|around|above|below|range of)(?: an?| the)?"
    r"|(?<!\w)(?:به|از|تا|در سطح))\s*$"
)
_LINK = re.compile(r"\s*(?:to|به)\s*")
_REVISED = re.compile(r"\brevis|بازنگری|اصلاح|تجدید نظر")
_JOIN = re.compile(r"\s*(?:-|–|to|and|تا|و)\s*")
#: the month, not the verb
MONTH_MAY = re.compile(r"\b(?:in|since|for|of|from|to|until|by|early|mid|late) may\b|\bmay \d")
_MONTHS = [
    r"january|jan|ژانویه", r"february|feb|فوریه", r"march|mar|مارس", r"april|apr|اوریل",
    r"(?<=in )may|(?<=for )may|ماه مه|مه", r"june|jun|ژوین", r"july|jul|ژوییه|جولای",
    r"august|aug|اوت|اگوست", r"september|sept?|سپتامبر", r"october|oct|اکتبر",
    r"november|nov|نوامبر", r"december|dec|دسامبر",
]  # fmt: skip
_MONTH = re.compile("|".join(rf"(?P<m{i}>\b(?:{m})\b)" for i, m in enumerate(_MONTHS)))
#: a result compared with a forecast is still a result: "0.2% vs 0.2% expected"
COMPARED = re.compile(
    r"\b(?:vs|versus|than|as|above|below|beats?|miss(?:es)?|tops?)\b(?:[^.;]|\.\d){0,30}?"
    r"\b(?:expect\w*|forecasts?|estimates?|estimated|consensus)\b"
    r"|(?<!\w)(?:از|با|خلاف|مطابق|برابر) (?:\w+ )?(?:پیش بینی|انتظار)(?: ?ها|ات)?(?!\w)"
)
_WORD = re.compile(r"\w+")


@dataclass(frozen=True, slots=True)
class Fact:
    """One figure with what its clause says about it."""

    quantity: q.Quantity
    moves: frozenset[str]  # up / down in the clause (and the written sign)
    sentence_moves: frozenset[str]
    sides: frozenset[str]  # "0a", "0b": side of an ``opposites`` pair
    role: str | None
    assets: frozenset[str]
    months: frozenset[int]
    periods: tuple[int, ...]  # months of the whole sentence, in order
    level: bool

    @property
    def trivial(self) -> bool:
        """A date or a small count: its clause says nothing about its direction."""
        quantity = self.quantity
        if quantity.unit is not None or quantity.exponent:
            return False
        value = quantity.mantissa
        return value == value.to_integral_value() and (value <= 31 or 1900 <= value <= 2100)


@dataclass(frozen=True, slots=True)
class Reading:
    """A text with every figure and what its clause says about it."""

    lines: list[q.Line]
    facts: list[Fact]
    text: str  # normalized, all lines


class _Markers:
    """Words that say which figure is which, looked for right before or right after it."""

    def __init__(self, words: KeywordSet, reach: int, *, before: bool) -> None:
        self._matcher = KeywordMatcher(words.all())
        self._reach = reach
        self._before = before

    def near(self, text: str) -> bool:
        for match in self._matcher.spans(text):
            gap = text[match[1] :] if self._before else text[: match[0]]
            if len(_WORD.findall(gap)) <= self._reach:
                return True
        return False


class FinanceGuard:
    def __init__(self, config: AppConfig, classifier: MarketClassifier | None = None) -> None:
        words = config.guard
        editorial = config.editorial
        self._similarity = config.pipeline.guard.evidence_min_similarity
        self._assets = classifier or MarketClassifier(config)
        self._moves = {
            name: KeywordMatcher(getattr(words.directions, name).all())
            for name in ("up", "down", "above", "below")
        }
        self._pairs = [
            (KeywordMatcher(pair.a.all()), KeywordMatcher(pair.b.all())) for pair in words.opposites
        ]
        self._causes = KeywordMatcher(words.causes.all())
        self._weak_fa = KeywordMatcher(words.weak_causes.fa)
        self._weak_source = KeywordMatcher(words.weak_causes.all())
        self._hedges = KeywordMatcher(words.hedges.all())
        self._not_previous = KeywordMatcher(words.not_previous.all())
        self._forecast = (
            _Markers(words.forecast_before, 3, before=True),
            _Markers(words.forecast_after, 2, before=False),
        )
        self._previous = (
            _Markers(words.previous_before, 1, before=True),
            _Markers(words.previous_after, 1, before=False),
        )
        self._forbidden = KeywordMatcher(editorial.forbidden_phrases.all())
        self._promo = KeywordMatcher(editorial.promo_phrases.all())
        self._allegations = KeywordMatcher(editorial.allegation_words.all())

    # ---------------------------------------------------------------- entry
    def check(self, draft: SummaryDraft, source: str, language: str) -> GuardReport:
        """``source``: exactly the text the AI was given (headline first), in ``language``."""
        report = GuardReport()
        self._wording(draft, source, report)
        self._check_assets(draft, source, report)
        if draft.event_type == EventType.ANALYST_OPINION.value:
            self._speaker(draft, report)
        try:
            original = self._read(source, language)
        except q.UnknownNotation:
            report.add("language_unsupported", language)
            return report
        persian = self._read("\n".join(draft.texts()), "fa")
        self._numbers(persian, original, language, report)
        for fact in persian.facts:
            self._meaning(fact, persian, original, report)
        self._movement(persian, original, report)
        self._figures(draft, original, report)
        self._check_causes(draft, persian, original, source, report)
        self._certainty(persian, original, report)
        return report

    # ---------------------------------------------------------------- reading
    def read(self, text: str, language: str) -> Reading:
        """For comparing two sources (domain/stories.py). An unknown notation: no figures."""
        try:
            return self._read(text, language)
        except q.UnknownNotation:
            return Reading([], [], normalize_for_match(text))

    def _read(self, text: str, language: str) -> Reading:
        lines = q.read(text, language)
        facts = [fact for line in lines for fact in self._facts(line)]
        return Reading(lines, facts, "\n".join(line.text for line in lines))

    def _facts(self, line: q.Line) -> list[Fact]:
        spans = [(n.start, n.end) for n in line.quantities]
        clauses = _split(line.text, _CLAUSE, spans)
        sentences = _split(line.text, _SENTENCE, spans)
        facts: list[Fact] = []
        for index, number in enumerate(line.quantities):
            start, end = next(c for c in clauses if c[0] <= number.start < c[1])
            clause = line.text[start:end]
            whole = next(s for s in sentences if s[0] <= number.start < s[1])
            moves = self._moves_in(clause)
            if number.sign:
                moves = frozenset({"down" if number.sign < 0 else "up"})
            before = line.text[start : number.start]
            after = line.text[number.end : end]
            previous = line.quantities[index - 1] if index else None
            if previous is not None and previous.end > start:
                before = line.text[previous.end : number.start]
            level = bool(_LEVEL.search(before))
            if facts and _JOIN.fullmatch(before):  # "to 3.50%-3.75%"
                level = level or facts[-1].level
            # "the prior figure was revised from 701K to 632K": both are earlier figures
            revised = facts and _LINK.fullmatch(before) and _REVISED.search(clause)
            following = line.quantities[index + 1] if index + 1 < len(spans) else None
            shared = following is not None and following.start < end
            facts.append(
                Fact(
                    quantity=number,
                    moves=moves,
                    sentence_moves=self._moves_in(line.text[whole[0] : whole[1]]),
                    sides=self._sides(clause),
                    role=facts[-1].role if revised else self._role(before, "" if shared else after),
                    assets=frozenset(self._assets.names_in(clause)),
                    months=months_in(clause),
                    periods=_periods(line.text[whole[0] : whole[1]]),
                    level=level,
                )
            )
        return facts

    def _moves_in(self, text: str) -> frozenset[str]:
        return frozenset(name for name in ("up", "down") if self._moves[name].find(text))

    def moves(self, text: str) -> frozenset[str]:
        """Which directions (up / down) a piece of text speaks of."""
        return self._moves_in(normalize_for_match(text))

    def _sides(self, text: str) -> frozenset[str]:
        found = set()
        for index, (a, b) in enumerate(self._pairs):
            if a.find(text):
                found.add(f"{index}a")
            if b.find(text):
                found.add(f"{index}b")
        return frozenset(found)

    def _role(self, before: str, after: str) -> str | None:
        if self._forecast[0].near(before) or self._forecast[1].near(after):
            return FORECAST
        for start, end in self._not_previous.spans(before):
            before = before[:start] + " " + before[end:]
        if self._previous[0].near(before) or self._previous[1].near(after):
            return PREVIOUS
        return None

    # ---------------------------------------------------------------- numbers
    def _numbers(
        self, persian: Reading, original: Reading, language: str, report: GuardReport
    ) -> None:
        source = [fact.quantity for fact in original.facts]
        words = q.plain_words(original.lines)
        for fact in persian.facts:
            self._number(fact.quantity, source, words, _shown(persian, fact), report)
        known = q.bare_scales(original.lines, language) | {n.exponent for n in source}
        for exponent in q.bare_scales(persian.lines, "fa") - known:
            report.add("scale_changed", f"10^{exponent}")

    @staticmethod
    def _number(
        number: q.Quantity,
        source: list[q.Quantity],
        words: frozenset[Decimal],
        shown: str,
        report: GuardReport,
    ) -> bool:
        same = [s for s in source if s.same_value(number)]
        if not same:
            if number.unit is None and number.values & words:
                return True
            other = any(_digits(s) == _digits(number) for s in source)
            scaled = other and (number.exponent or any(s.exponent for s in source))
            report.add("scale_changed" if scaled else "number_not_in_source", shown)
            return False
        if any(s.same_unit(number) for s in same):
            return True
        if number.unit is None:
            if any(not s.critical for s in same):
                return True
            report.add("unit_missing", f"{shown} ({same[0].unit})")
        else:
            report.add("unit_changed", f"{shown} ({same[0].unit or '—'})")
        return False

    # ---------------------------------------------------------------- what a figure means
    @staticmethod
    def _twins(quantity: q.Quantity, original: Reading) -> list[Fact]:
        return [
            f
            for f in original.facts
            if f.quantity.same_value(quantity) and f.quantity.same_unit(quantity)
        ]

    def _meaning(
        self, fact: Fact, persian: Reading, original: Reading, report: GuardReport
    ) -> None:
        twins = self._twins(fact.quantity, original)
        if not twins or fact.trivial:
            return
        shown = _shown(persian, fact)
        moves = frozenset().union(*(t.moves for t in twins))
        if len(fact.moves) == 1 and moves and not fact.moves & moves:
            report.add("direction_reversed", shown)
        elif fact.quantity.sign < 0 and "down" not in moves:
            report.add("sign_added", shown)
        elif _all_negative(twins) and "down" not in fact.moves | fact.sentence_moves:
            report.add("sign_lost", shown)
        sides = frozenset().union(*(t.sides for t in twins))
        for side in fact.sides - sides:
            if _other(side) in sides:
                report.add("term_reversed", shown)
        months = frozenset().union(*(t.months for t in twins))
        if fact.months and months and not fact.months & months:
            report.add("period_changed", shown)
        roles = {t.role for t in twins}
        # the earlier figure told with its own month («در اکتبر ۰٫۲ درصد») is clear enough
        dated = roles == {PREVIOUS} and bool(fact.months & months)
        if (fact.role == FORECAST and FORECAST not in roles) or (
            fact.role is None and None not in roles and not dated
        ):
            report.add("figure_role", f"{shown}: {fact.role or 'actual'}")
        assets = [t.assets for t in twins if t.assets]
        if len(fact.assets) == 1 and assets and not any(fact.assets & a for a in assets):
            report.add("asset_swapped", f"{shown}: {', '.join(sorted(fact.assets))}")

    def _movement(self, persian: Reading, original: Reading, report: GuardReport) -> None:
        """Without figures too: «افزایش داد» for "cuts rates"."""
        has = {name: bool(m.find(original.text)) for name, m in self._moves.items()}
        signs = {fact.quantity.sign for fact in original.facts}  # "payrolls (-6,000)"
        source = {"up": has["up"] or 1 in signs, "down": has["down"] or -1 in signs}
        for name, matcher in self._moves.items():
            hits = matcher.find(persian.text)
            side = {"above": "up", "below": "down"}.get(name, name)
            if not hits or source[side] or (name != side and has[name]):
                continue
            opposite = source["down" if side == "up" else "up"]
            kind = "direction_reversed" if opposite else "direction_not_in_source"
            report.add(kind, hits[0])
        # the headline on its own: the body may hold both directions
        if persian.lines and original.lines:
            mine = self._moves_in(persian.lines[0].text)
            theirs = self._moves_in(original.lines[0].text)
            if len(mine) == 1 and len(theirs) == 1 and mine != theirs:
                report.add("direction_reversed", "title")
        mine, theirs = self._sides(persian.text), self._sides(original.text)
        for side in sorted(mine - theirs):
            if _other(side) in theirs and _other(side) not in mine:
                index, half = int(side[:-1]), side[-1] == "b"
                report.add("term_reversed", self._pairs[index][half].find(persian.text)[0])

    # ---------------------------------------------------------------- actual | forecast | previous
    def _figures(self, draft: SummaryDraft, original: Reading, report: GuardReport) -> None:
        if draft.figures is None:
            return
        source = [fact.quantity for fact in original.facts]
        actual: list[Fact] = []
        for role, text in draft.figures.model_dump().items():
            if not text:
                continue
            line = q.read_line(text, "fa")
            if len(line.quantities) != 1 or len(text) > 40 or "\n" in text:
                report.add("figure_format", f"{role}: {text}")
                continue
            number = line.quantities[0]
            rest = line.text[: number.start] + line.text[number.end :]
            if len(rest.strip()) > 15 or re.search(r"[a-z@/<]", rest):
                report.add("figure_format", f"{role}: {text}")
                continue
            if not self._number(number, source, frozenset(), f"{role}: {text}", report):
                continue
            twins = self._twins(number, original)
            wanted = None if role == "actual" else role
            twins = [
                t
                for t in twins
                if t.role == wanted
                or (role == PREVIOUS and t.role is None and _month_before(t, actual))
            ]
            if role == "actual":
                actual = twins
            if not twins:
                report.add("figure_role", f"{role}: {text}")
            elif number.sign < 0 and not any("down" in t.moves for t in twins):
                report.add("sign_added", f"{role}: {text}")
            elif number.sign >= 0 and _all_negative(twins):
                report.add("sign_lost", f"{role}: {text}")

    # ---------------------------------------------------------------- assets
    def _check_assets(self, draft: SummaryDraft, source: str, report: GuardReport) -> None:
        known = self.source_assets(source)
        for symbol in sorted(self._assets.assets_in("\n".join(draft.texts())) - known):
            if not re.search(rf"(?<![\w$]){re.escape(symbol)}(?!\w)", source):
                report.add("asset_not_in_source", symbol)

    def source_assets(self, source: str) -> set[str]:
        return self._assets.assets_in(source)

    # ---------------------------------------------------------------- causes, certainty, wording
    def _check_causes(
        self,
        draft: SummaryDraft,
        persian: Reading,
        original: Reading,
        source: str,
        report: GuardReport,
    ) -> None:
        """«به دلیل …» only when the source says so, with the source's own words as evidence."""
        hits = self._causes.find(persian.text)
        if not hits:
            return
        weak = all(self._weak_fa.find(hit) for hit in hits)

        def states_cause(text: str) -> bool:
            return bool(self._causes.find(text) or (weak and self._weak_source.find(text)))

        if not states_cause(original.text):
            report.add("cause_not_in_source", hits[0])
            return
        for cause in draft.causes:
            if window_similarity(cause.evidence, source) < self._similarity:
                report.add("cause_without_evidence", cause.evidence[:80] or cause.text[:80])
            elif states_cause(normalize_for_match(cause.evidence)):
                return
        report.add("cause_without_evidence", hits[0])

    def _certainty(self, persian: Reading, original: Reading, report: GuardReport) -> None:
        if not original.lines:
            return
        title = COMPARED.sub(" ", MONTH_MAY.sub(" ", original.lines[0].text))
        hedges = self._hedges.find(title)
        if hedges and not self._hedges.find(persian.text):
            report.add("certainty_raised", hedges[0])

    def _wording(self, draft: SummaryDraft, source: str, report: GuardReport) -> None:
        text = normalize_for_match(" . ".join(draft.texts()))
        for hit in self._forbidden.find(text):
            report.add("forbidden_phrase", hit)
        for hit in self._promo.find(text):
            report.add("promotion", hit)
        hits = self._allegations.find(text)
        if hits and not self._allegations.find(normalize_for_match(source)):
            report.add("allegation_added", hits[0])

    @staticmethod
    def _speaker(draft: SummaryDraft, report: GuardReport) -> None:
        body = normalize_for_match(" ".join(draft.texts()))
        for entity in draft.entities:
            name = normalize_for_match(entity.fa)
            if entity.type in ("person", "organization", "company") and name and name in body:
                return
        report.add("opinion_without_speaker", draft.title[:60])


def _digits(number: q.Quantity) -> tuple[int, ...]:
    """The figures without their scale: 1.250 million and 1.25 billion."""
    return number.mantissa.normalize().as_tuple().digits


def _other(side: str) -> str:
    return side[:-1] + ("b" if side[-1] == "a" else "a")


def months_in(text: str) -> frozenset[int]:
    return frozenset(int((m.lastgroup or "m0")[1:]) for m in _MONTH.finditer(text))


def _periods(text: str) -> tuple[int, ...]:
    return tuple(int((m.lastgroup or "m0")[1:]) for m in _MONTH.finditer(text))


def _month_before(fact: Fact, actual: list[Fact]) -> bool:
    """Statistics offices write the earlier figure as "In September, production grew by 0.6%":
    a sentence about the month right before the one the actual figure belongs to."""
    return len(set(fact.periods)) == 1 and any(
        a.periods and (a.periods[0] - fact.periods[0]) % 12 == 1 for a in actual
    )


def _all_negative(facts: list[Fact]) -> bool:
    """Every mention in the source is a fall ("-0.2%", "fell 0.2%"), not a level it fell to."""
    return all(
        f.quantity.sign < 0 or (f.moves == frozenset({"down"}) and not f.level) for f in facts
    )


def _shown(reading: Reading, fact: Fact) -> str:
    for line in reading.lines:
        if any(n is fact.quantity for n in line.quantities):
            return line.text[fact.quantity.start : fact.quantity.end].strip()
    return format(fact.quantity.mantissa, "f")


def _split(
    text: str, boundary: re.Pattern[str], protected: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Pieces of the text between boundaries; a boundary inside a figure does not count."""
    pieces, start = [], 0
    for match in boundary.finditer(text):
        if any(a < match.end() and match.start() < b for a, b in protected):
            continue
        pieces.append((start, match.end()))
        start = match.end()
    pieces.append((start, len(text) + 1))
    return pieces
