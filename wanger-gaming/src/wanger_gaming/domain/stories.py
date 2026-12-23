"""Stories: reports of the same event by several outlets, kept together. Pure, no AI, no embeddings.

A report joins a story when both name the same game (or, without a game, share a name) and their
English texts overlap. Two different games never join. Conservative on purpose: a wrong merge
hides news, a missed merge only costs one more post. The thresholds were chosen on real headlines
(tests/fixtures/story_pairs.yaml).

Also here: which reports are independent (one owner, one copied text or one quoted outlet = one
origin), what two reports state differently, and which claims another report supports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from wanger_gaming.config.models import StoriesConfig
from wanger_gaming.domain.enums import EventType
from wanger_gaming.domain.languages import versions_in
from wanger_gaming.domain.names import has_name
from wanger_gaming.domain.releases import Relation, date_of, relation
from wanger_gaming.domain.text import normalize_for_match, to_ascii_digits, tokens

#: events a game or a studio rarely has twice in two days: less overlap is enough
FAMILIES: dict[EventType, str] = {
    EventType.RELEASE_DATE: "date",
    EventType.DELAY: "date",
    EventType.CANCELLATION: "cancellation",
    EventType.SERVER_SHUTDOWN: "shutdown",
    EventType.LAYOFFS: "layoffs",
}
DENIAL = re.compile(
    r"\b(den(y|ies|ied)|debunk(s|ed)?|not true|untrue|no truth|shot down|shoots down|"
    r"dismiss(es|ed) (the )?(rumou?rs?|reports?|claims?))\b",
    re.IGNORECASE,
)
#: words of a repeat that may still bring something new: such a report gets its own AI text
NEWS_HINTS = re.compile(
    r"\b(confirm(s|ed)?|official(ly)?|delay(s|ed)?|postponed?|pushed back|cancel(s|led|ed)?|"
    r"update:|updated|statement|responds?|apologi[sz]es?|den(y|ies|ied)|debunk(s|ed)?)\b",
    re.IGNORECASE,
)
_COMMON_WORDS = """
the a an and or of in on at to for with from by as is are was were be been has have had after before
over new says said say will would could should may their his her its this that it you your we our
not but more out up now how what who when than into about just get gets one also game games
developer studio
"""
_STOP = frozenset(_COMMON_WORDS.split())
_ENDING = re.compile(r"(ing|ed|es|s)$")
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8"} | {
    "ix": "9", "xi": "11", "xii": "12", "xiii": "13", "xiv": "14", "xv": "15", "xvi": "16",
}  # fmt: skip


class StoryRole(StrEnum):
    LEAD = "lead"  # its post is the story's post
    SUPPORT = "support"  # the same news elsewhere: no post of its own
    UPDATE = "update"  # something new: a reply to the story's post
    CONTRADICTION = "contradiction"  # states it differently: a human decides


def family(event: str | None) -> str:
    try:
        return FAMILIES.get(EventType(event or "other"), "")
    except ValueError:
        return ""


def game_key(name: str | None, aliases: Mapping[str, str] | None = None) -> str:
    """``GTA VI`` and ``Grand Theft Auto 6`` → the same key (aliases: config)."""
    words = [w for w in normalize_for_match(name or "").split() if w != "the"]
    words = [w if n == 0 else _ROMAN.get(w, w) for n, w in enumerate(words)]
    out: list[str] = []
    for word in words:
        out += (aliases or {}).get(word, word).split()
    return " ".join(out)[:200]


def content_words(text: str) -> frozenset[str]:
    found = (t for t in tokens(text) if len(t) > 1 and t not in _STOP)
    return frozenset(_ENDING.sub("", t) if len(t) > 4 else t for t in found)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """How much of the shorter text is in the longer one."""
    return len(a & b) / max(8, min(len(a), len(b))) if a and b else 0.0


@dataclass(frozen=True, slots=True)
class View:
    """What matching knows about a report or a story."""

    game: str  # game_key, "" when the news is not about one game
    names: frozenset[str]  # keys of games, series, studios, products and people
    title: str
    title_words: frozenset[str]
    words: frozenset[str]
    family: str
    at: datetime
    story_id: int = 0


@dataclass(frozen=True, slots=True)
class Match:
    story_id: int
    title: float
    text: float

    @property
    def strength(self) -> float:
        return max(self.title, self.text)


def compare(a: View, b: View, cfg: StoriesConfig, *, strict: bool = False) -> Match | None:
    """``strict``: before the AI, when nothing but the outlet's own words is known."""
    if abs(a.at - b.at) > timedelta(hours=cfg.window_hours):
        return None
    if a.game and b.game and a.game != b.game:
        return None
    if not a.names & b.names and not (a.game and a.game == b.game):
        return None
    va, vb = set(versions_in(a.title)), set(versions_in(b.title))
    if va and vb and not va & vb:
        return None  # patch 1.2 and patch 1.3
    title, text = jaccard(a.title_words, b.title_words), overlap(a.words, b.words)
    if strict:
        ok = text >= cfg.min_text_overlap_before_ai
    else:
        same_event = bool(a.family) and a.family == b.family
        needed = cfg.min_text_overlap_same_event if same_event else cfg.min_text_overlap
        ok = text >= needed or title >= cfg.min_title_jaccard
    return Match(b.story_id, title, text) if ok else None


def best_match(
    report: View, stories: Iterable[View], cfg: StoriesConfig, *, strict: bool = False
) -> Match | None:
    found = [m for s in stories if (m := compare(report, s, cfg, strict=strict)) is not None]
    return max(found, key=lambda m: (m.strength, m.story_id), default=None)


# ------------------------------------------------------------------ independence


def cited_outlets(text: str, outlets: Iterable[str]) -> list[str]:
    """Outlets a report names: it repeats their news."""
    return [name for name in outlets if has_name(name, text, case=True)]


def origins(reports: Sequence[Mapping[str, Any]], copied_from: float) -> list[set[int]]:
    """Article ids per independent origin. Reports of one owner, copies of one text, a report and
    the outlet it cites, and two reports citing the same outlet are ONE origin."""
    groups: list[tuple[set[int], set[str], list[frozenset[str]]]] = []
    for report in reports:
        ids = {int(report["article_id"])}
        marks = {f"group:{report['group']}", f"outlet:{report['source']}"}
        marks |= {f"outlet:{name}" for name in report.get("cites") or ()}
        words = [content_words(str(report.get("text") or ""))]
        for group in [
            g
            for g in groups
            if g[1] & marks or any(jaccard(words[0], w) >= copied_from for w in g[2])
        ]:
            groups.remove(group)
            ids, marks, words = ids | group[0], marks | group[1], words + group[2]
        groups.append((ids, marks, words))
    return [g[0] for g in groups]


# ------------------------------------------------------------------ what a report states


@dataclass(frozen=True, slots=True)
class Difference:
    kind: str  # release | layoffs | sales | deal_value | denial
    a: Mapping[str, Any]  # the earlier report
    b: Mapping[str, Any]
    #: a later event or a correction, not two versions of the same fact
    is_change: bool

    def as_dict(self) -> dict[str, Any]:
        def side(report: Mapping[str, Any]) -> dict[str, Any]:
            value: Any = None
            if self.kind == "release":
                value = report.get("release")
            elif self.kind != "denial":
                value = report["figures"][self.kind]
            return {
                "source": report["source"],
                "article_id": report["article_id"],
                "value": value,
                "denies": bool(report.get("denial")),
            }

        return {"kind": self.kind, "a": side(self.a), "b": side(self.b)}


def _platforms_apart(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    pa, pb = set(a.get("platforms") or ()), set(b.get("platforms") or ())
    return bool(pa and pb and not pa & pb)


def differences(
    old: Mapping[str, Any], new: Mapping[str, Any], tolerance: float
) -> list[Difference]:
    """What two reports of one story state differently. Nobody picks a side here."""
    found = []
    correction = old["group"] == new["group"] or bool(new.get("official"))
    a, b = date_of(old.get("release")), date_of(new.get("release"))
    if a is not None and b is not None and not _platforms_apart(old, new):
        moved = new.get("event") == "delay" and old.get("event") != "delay"
        if relation(a, b) in (Relation.LATER, Relation.EARLIER):
            found.append(Difference("release", old, new, correction or moved))
    fa, fb = old.get("figures") or {}, new.get("figures") or {}
    for kind in sorted(set(fa) & set(fb)):
        if fa[kind].get("currency") != fb[kind].get("currency"):
            continue
        x, y = float(fa[kind]["value"]), float(fb[kind]["value"])
        if abs(x - y) > tolerance * max(x, y):
            found.append(Difference(kind, old, new, correction))
    denier, other = (old, new) if old.get("denial") else (new, old)
    if bool(old.get("denial")) != bool(new.get("denial")) and (
        other.get("rumor") or denier.get("official")
    ):
        found.append(Difference("denial", old, new, False))
    return found


def news_in(known: Sequence[Mapping[str, Any]], new: Mapping[str, Any]) -> str:
    """What a report adds to a story ('' = nothing worth a post)."""
    if all(r.get("rumor") for r in known) and new.get("official") and not new.get("rumor"):
        return "official_confirmation"
    event = str(new.get("event") or "")
    date = date_of(new.get("release"))
    dates = [d for r in known if (d := date_of(r.get("release"))) is not None]
    once = event in ("delay", "cancellation", "server_shutdown")
    first = once and all(r.get("event") != event for r in known)
    # outlets label one news differently: a "delay" to the date we already have is not new
    if first and not (date and any(relation(d, date) is Relation.SAME for d in dates)):
        return event
    exact = date is not None and bool(date.month or date.quarter)
    if date is not None and exact and all(relation(d, date) is Relation.NARROWER for d in dates):
        return "release_date"
    return ""


def against_story(
    known: Sequence[Mapping[str, Any]], new: Mapping[str, Any], tolerance: float
) -> list[Difference]:
    """Compared with the newest value the story has of each fact: a repeat of an update does not
    contradict what the update already replaced."""
    seen: set[str] = set()
    found = []
    for old in reversed([r for r in known if r.get("role") != StoryRole.CONTRADICTION.value]):
        has = {str(k) for k in old.get("figures") or {}} | {"denial"}
        if old.get("release") and not _platforms_apart(old, new):
            has.add("release")
        found += [d for d in differences(old, new, tolerance) if d.kind in has - seen]
        seen |= has
    return found


# ------------------------------------------------------------------ claims

REPORTED, CONFIRMED, DENIED, UNVERIFIED = "reported", "confirmed", "denied", "unverified"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_NAME = re.compile(r"(?<![\w'’])[A-Z][\w'’&\-]{2,}")


def claim_keys(claim: str) -> tuple[set[str], set[str]]:
    """The numbers and names another report must also have to support this claim."""
    text = to_ascii_digits(claim)
    names = {m.group(0) for m in _NAME.finditer(text) if m.start() > 0}
    return set(_NUMBER.findall(text)), names


def supports(claim: str, other: str) -> bool:
    """Same numbers, same names and mostly the same words. Both texts are English."""
    numbers, names = claim_keys(claim)
    if len(numbers) + len(names) < 2 or DENIAL.search(other):
        return False
    other = to_ascii_digits(other)
    words = content_words(claim)
    return (
        numbers <= set(_NUMBER.findall(other))
        and all(has_name(n, other) for n in names)
        and len(words & content_words(other)) >= 0.6 * len(words)
    )


_MONTH = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)(?:[a-z]{0,2}\b|uary|ruary|ch|il|e|y|ust"
    r"|tember|ober|ember)"
)
_SEASON = re.compile(r"\b(?:spring|summer|autumn|fall|winter|early|mid|late)\b", re.I)


def facts(text: str) -> set[str]:
    """Numbers, months and seasons: a report with one of these that the story does not have may
    bring news, or contradict it."""
    plain = to_ascii_digits(text)
    found = {n.rstrip(".,") for n in _NUMBER.findall(plain)}
    found |= {m.group(1) for m in _MONTH.finditer(plain)}
    return found | {m.group(0).lower() for m in _SEASON.finditer(plain)}


def claim_status(*, origins_supporting: int, denied: bool, rumor: bool, evidence: bool) -> str:
    """A rumour is never "confirmed" by other outlets repeating it."""
    if denied:
        return DENIED
    if not evidence or rumor:
        return UNVERIFIED
    return CONFIRMED if origins_supporting >= 2 else REPORTED
