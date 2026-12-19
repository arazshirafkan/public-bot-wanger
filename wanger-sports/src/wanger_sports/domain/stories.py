"""Stories (Phase 3, spec C2 SportsStoryCluster / C6): reports of the same event, kept together.

Pure and deterministic (no embeddings, no AI call): a report joins a story when, inside the time
window, its sport and event family fit and it shares enough names (glossary / AI entities,
original spellings) or title words with the story. A transfer story is about one player: two
transfer reports with different players never join. Conservative on purpose — a wrong merge
hides news, a missed merge only costs one more post.

Also here: which reports are independent (five sites running one agency's text = one source),
contradictions between reports (score, fee, contract, return date …) and whether a report
brings something new to a published story (an upgrade worth an update post).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from wanger_sports.domain.summary import TRANSFER_LEVELS
from wanger_sports.domain.text import normalize_for_match, to_ascii_digits, tokens

#: event types that describe the same kind of event (a result and its report are one story)
FAMILIES: dict[str, str] = {
    "transfer": "transfer",
    "transfer_rumor": "transfer",
    "contract": "transfer",
    "match_result": "match",
    "match_report": "match",
    "lineup": "match",
    "match_preview": "preview",
    "fixture": "preview",
    "injury": "injury",
    "suspension": "discipline",
    "legal_disciplinary": "discipline",
    "coaching_change": "coaching",
    "press_conference": "press",
}
#: words that say a report is not new: it repeats or denies
DENIAL = re.compile(
    r"\b(den(y|ies|ied)|rejects? (the )?reports?|false|not true|rubbish|fake news)\b|تکذیب",
    re.IGNORECASE,
)
_SCORE = re.compile(r"(?<![\d.])(\d{1,3})\s*[-–:]\s*(\d{1,3})(?![\d.])")
_STOP = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "from",
        "by",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "has",
        "have",
        "had",
        "after",
        "before",
        "over",
        "vs",
        "v",
        "new",
        "says",
        "said",
        "will",
        "would",
        "could",
        "their",
        "his",
        "her",
        "its",
        "this",
        "that",
    ]
)


def family(event_type: str | None) -> str:
    return FAMILIES.get(event_type or "other", event_type or "other")


def name_keys(names: Iterable[str]) -> set[str]:
    return {k for k in (normalize_for_match(n) for n in names) if len(k) >= 3}


def name_groups(groups: Iterable[Iterable[str]]) -> tuple[frozenset[str], ...]:
    """One frozenset of match keys per name (its spellings); empty groups dropped, merged when
    two names share a spelling."""
    out: list[set[str]] = []
    for group in groups:
        keys = name_keys(group)
        if not keys:
            continue
        for existing in out:
            if existing & keys:
                existing |= keys
                break
        else:
            out.append(set(keys))
    return tuple(frozenset(g) for g in out)


def title_words(title: str) -> set[str]:
    return {t for t in tokens(title) if len(t) >= 3 and t not in _STOP}


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def scores_in(text: str) -> set[str]:
    """Match scores written in the text ("2-1", "2:1"); normalised as "2-1"."""
    return {f"{a}-{b}" for a, b in _SCORE.findall(to_ascii_digits(text))}


@dataclass(frozen=True, slots=True)
class StoryView:
    """What matching needs to know about a story."""

    story_id: int
    sport: str | None
    family: str
    names: frozenset[str]
    words: frozenset[str]
    player_key: str | None
    last_updated: datetime


@dataclass(frozen=True, slots=True)
class Candidate:
    """A report looking for its story."""

    sport: str | None
    family: str | None  # None before the AI: any family
    names: frozenset[str]
    words: frozenset[str]
    player_key: str | None
    at: datetime
    #: the spellings of each name (glossary original + aliases): one group = ONE shared name
    groups: tuple[frozenset[str], ...] = ()

    def shared(self, names: frozenset[str]) -> int:
        if self.groups:
            return sum(1 for g in self.groups if g & names)
        return len(self.names & names)


@dataclass(frozen=True, slots=True)
class Match:
    story_id: int
    shared_names: int
    title_jaccard: float

    @property
    def strength(self) -> float:
        return self.shared_names + self.title_jaccard * 2


@dataclass(frozen=True, slots=True)
class MatchRules:
    window_hours: float = 36
    min_shared_names: int = 2
    min_title_jaccard: float = 0.5
    min_title_jaccard_with_one_name: float = 0.3
    #: a floor on title similarity for every match (before the AI the event family is unknown)
    min_title_jaccard_always: float = 0.0


def match(cand: Candidate, stories: Sequence[StoryView], rules: MatchRules) -> Match | None:
    """The best story for a report, or None (a new story)."""
    best: Match | None = None
    window = timedelta(hours=rules.window_hours)
    for story in stories:
        if abs(cand.at - story.last_updated) > window:
            continue
        if (
            cand.sport
            and story.sport
            and cand.sport != story.sport
            and "other"
            not in (
                cand.sport,
                story.sport,
            )
        ):
            continue
        if cand.family is not None and cand.family != story.family:
            continue
        if cand.player_key and story.player_key and cand.player_key != story.player_key:
            continue  # a transfer story is about one player
        shared = cand.shared(story.names)
        sim = jaccard(set(cand.words), set(story.words))
        if sim < rules.min_title_jaccard_always:
            continue
        ok = (
            shared >= rules.min_shared_names
            or (shared >= 1 and sim >= rules.min_title_jaccard_with_one_name)
            or sim >= rules.min_title_jaccard
        )
        if not ok:
            continue
        found = Match(story.story_id, shared, sim)
        if best is None or found.strength > best.strength:
            best = found
    return best


# ------------------------------------------------------------------ independence


@dataclass(frozen=True, slots=True)
class Report:
    article_id: int
    source_id: str
    owner_group: str
    reliability: int
    primary: bool  # official club / league / federation / player account
    text: str


def origins(reports: Sequence[Report], syndication_min_jaccard: float = 0.8) -> list[list[Report]]:
    """Group reports into independent origins: the same owner group, or nearly the same text
    (a syndicated agency copy) = one origin. Most reliable origin first."""
    parent = list(range(len(reports)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    words = [set(tokens(r.text)) for r in reports]
    for i, a in enumerate(reports):
        for j in range(i + 1, len(reports)):
            b = reports[j]
            if a.owner_group == b.owner_group or jaccard(words[i], words[j]) >= (
                syndication_min_jaccard
            ):
                parent[find(i)] = find(j)
    groups: dict[int, list[Report]] = {}
    for i, report in enumerate(reports):
        groups.setdefault(find(i), []).append(report)

    def key(group: list[Report]) -> tuple[bool, int]:
        best = max(group, key=lambda r: (r.primary, r.reliability))
        return (not best.primary, -best.reliability)

    return sorted(groups.values(), key=key)


# ------------------------------------------------------------------ facts and contradictions


@dataclass(frozen=True, slots=True)
class Facts:
    """Checkable facts of one report (from its source text and its validated draft)."""

    article_id: int
    source_name: str
    scores: frozenset[str] = frozenset()
    transfer_level: str | None = None
    fee: str = ""
    contract_length: str = ""
    expected_return: str = ""
    suspension_length: str = ""
    denial: bool = False


@dataclass(frozen=True, slots=True)
class Contradiction:
    field: str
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


def _numbers(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\d+(?:[.,]\d+)?", to_ascii_digits(text)))


def contradictions(a: Facts, b: Facts) -> list[Contradiction]:
    """Facts the two reports state differently. Never resolved: both are shown (spec A6/C6)."""
    found: list[Contradiction] = []
    if a.scores and b.scores and not (a.scores & b.scores):
        found.append(
            Contradiction(
                "score", a.source_name, "، ".join(sorted(a.scores)), b.source_name,
                "، ".join(sorted(b.scores)),
            )
        )  # fmt: skip
    for name in ("fee", "contract_length", "expected_return", "suspension_length"):
        va, vb = getattr(a, name), getattr(b, name)
        if va and vb and _numbers(va) and _numbers(vb) and _numbers(va) != _numbers(vb):
            found.append(Contradiction(name, a.source_name, va, b.source_name, vb))
    if a.denial != b.denial:
        denier, other = (a, b) if a.denial else (b, a)
        found.append(
            Contradiction("denial", other.source_name, "گزارش", denier.source_name, "تکذیب")
        )
    return found


def is_upgrade(story_level: str | None, new: Facts, story_facts: Facts) -> bool:
    """Something new for a published story: a stronger transfer level, or a return date / fee /
    contract that the story did not have."""
    old = story_level or "rumor"
    level = new.transfer_level
    if (
        level in TRANSFER_LEVELS
        and old in TRANSFER_LEVELS
        and TRANSFER_LEVELS.index(level or "rumor") > TRANSFER_LEVELS.index(old)
    ):
        return True
    for name in ("fee", "contract_length", "expected_return", "suspension_length"):
        if getattr(new, name) and not getattr(story_facts, name):
            return True
    return False


#: what a report must say to be worth an AI call when it joins a published story (pre-AI)
UPGRADE_HINTS = re.compile(
    r"\b(official(ly)?|announced?|confirm(s|ed)?|completed?|signs?|signed|agreed|medical|"
    r"here we go|ruled out|out for|weeks?|months?|banned|suspended|fee|million|deny|denies|"
    r"denied)\b|رسما|رسمی|تکذیب",
    re.IGNORECASE,
)


def may_upgrade(text: str) -> bool:
    return bool(UPGRADE_HINTS.search(text))


# ------------------------------------------------------------------ claims (spec C6)

REPORTED, CONFIRMED, DENIED, UNVERIFIED = "reported", "confirmed", "denied", "unverified"
CLAIM_FA = {
    REPORTED: "گزارش‌شده",
    CONFIRMED: "تأییدشده",
    DENIED: "تکذیب‌شده",
    UNVERIFIED: "تأییدنشده",
}
_LATIN = re.compile(r"[A-Za-z][A-Za-z'’.-]{2,}")


def claim_keys(evidence: str) -> set[str]:
    """What another report must also contain to support a claim: its numbers and names."""
    numbers = set(_numbers(evidence))
    names = {w.lower() for w in _LATIN.findall(evidence) if w[0].isupper()}
    return numbers | names


def supports(evidence: str, other_text: str) -> bool:
    keys = claim_keys(evidence)
    if not keys:
        return False
    hay = to_ascii_digits(other_text).lower()
    hay_numbers = set(_numbers(hay))
    for key in keys:
        if key.replace(",", "").replace(".", "").isdigit():
            if key not in hay_numbers:
                return False
        elif key not in hay:
            return False
    return True


def claim_status(*, origins_supporting: int, denied: bool, has_evidence: bool) -> str:
    if denied:
        return DENIED
    if not has_evidence:
        return UNVERIFIED
    return CONFIRMED if origins_supporting >= 2 else REPORTED


@dataclass(slots=True)
class Timeline:
    """A story's timeline (spec C6): what happened when, newest last."""

    events: list[dict[str, Any]] = field(default_factory=list)

    def add(self, at: datetime, kind: str, **data: Any) -> None:
        self.events.append({"at": at.isoformat(), "kind": kind, **data})


def player_key(transfer: Mapping[str, Any] | None) -> str | None:
    if not transfer:
        return None
    key = normalize_for_match(str(transfer.get("player") or ""))
    return key or None
