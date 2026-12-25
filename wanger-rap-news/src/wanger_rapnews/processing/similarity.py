"""Same event? (spec §7 semantic duplicates, §11 story clustering; docs/DECISIONS.md D-29).
Pure functions, adapted from Wanger News' ``domain/similarity.py`` (copied, not imported: D-01).

The embedding cosine is the main signal: the model is multilingual, so a Persian post can
match an English article about the same release. Shared names (artists, works, labels) and
closeness in time support it, and two items with rule categories but none in common are never
one event ("X released a single" is not "X announced a concert"). The rule is conservative: a
wrong merge hides a different piece of news inside another event, a missed merge only shows
the same news twice — and an admin can still merge by hand.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.processing.normalize import normalize as text_form
from wanger_rapnews.processing.normalize import tokens

#: Latin and Cyrillic capitalised words that start sentences or are page furniture, not names
# fmt: off
_NOT_NAMES = frozenset({
     "a", "an", "the", "this", "that", "these", "those", "it", "its", "he", "she", "they", "we",
     "you", "i", "in", "on", "at", "by", "for", "from", "with", "as", "of", "to", "and", "or",
     "but", "if", "after", "before", "when", "while", "where", "why", "how", "what", "who",
     "new", "more", "most", "some", "many", "live", "watch", "breaking", "update", "video",
     "photos", "official", "music", "listen", "read", "here", "today", "yesterday", "tomorrow",
     "feat", "ft", "prod", "album", "single", "track", "ep", "mixtape",
})
# fmt: on


#: capitalised Latin / Cyrillic phrases ("Kendrick Lamar", "Моргенштерн")
_WORD = re.compile(r"\w+")  # the words of ``tokens`` (processing/normalize.py)
_CAP_PHRASE = re.compile(r"\b([A-ZА-ЯЁ][\w'’\-]*(?:\s+[A-ZА-ЯЁ][\w'’\-]*){0,3})")


def latin_names(text: str, limit: int = 30) -> list[str]:
    """Name candidates of Latin- and Cyrillic-script text (capitalised phrases), as written.
    Persian has no capital letters: there the registry and the AI's entities find names."""
    found: list[str] = []
    keys: set[str] = set()
    for hit in _CAP_PHRASE.finditer(text):
        words = hit.group(1).split()
        while words and words[0].lower() in _NOT_NAMES:
            words.pop(0)
        while words and words[-1].lower() in _NOT_NAMES:
            words.pop()
        phrase = " ".join(words)
        key = name_key(phrase)
        if len(key) < 3 or key in keys:
            continue
        keys.add(key)
        found.append(phrase)
        if len(found) >= limit:
            break
    return found


def _capitalised(word: str) -> bool | None:
    """True: the word's first cased letter is a capital; False: a small letter; None: no
    letter with a case (Persian, digits)."""
    for ch in word:
        if ch.isupper() or ch.istitle():
            return True
        if ch.islower():
            return False
    return None


def capitalised_keys(text: str, longest: int = 3) -> set[str]:
    """D-63: the name keys of every run of 1 … ``longest`` words that the text writes
    capitalised — each Latin / Cyrillic word with a capital first letter, at least one such
    word («Hichkas Releases New Album» holds «hichkas», «21 Savage» «21savage»; «hichkas
    style» holds neither). Keys as ``name_key`` makes them."""
    words = _WORD.findall(text_form(text, fold=False))
    marks = [_capitalised(w) for w in words]
    out: set[str] = set()
    for size in range(1, longest + 1):
        for i in range(len(words) - size + 1):
            run = marks[i : i + size]
            if False not in run and True in run:
                out.add("".join(name_key(w) for w in words[i : i + size]))
    return out


def ngram_keys(text: str, longest: int = 3, limit: int = 3000) -> list[str]:
    """The name keys of every run of 1 … ``longest`` words — what a registry spelling can be."""
    words = tokens(text)
    out: dict[str, None] = {}
    for size in range(1, longest + 1):
        for i in range(len(words) - size + 1):
            out.setdefault("".join(words[i : i + size]), None)
            if len(out) >= limit:
                return list(out)
    return list(out)


def normalize(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else [0.0 for _ in vector]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def add_to_centroid(
    centroid: Sequence[float] | None, members: int, vector: Sequence[float]
) -> list[float]:
    """The normalized running mean of the members' embeddings."""
    unit = normalize(vector)
    if not centroid or members <= 0 or len(centroid) != len(unit):
        return unit
    return normalize([c * members + v for c, v in zip(centroid, unit, strict=True)])


def merge_centroids(
    a: Sequence[float] | None, na: int, b: Sequence[float] | None, nb: int
) -> list[float] | None:
    """Two events' centroids weighted by their embedded members (an admin's merge)."""
    if not a or na <= 0:
        return normalize(b) if b else None
    if not b or nb <= 0 or len(a) != len(b):
        return normalize(a)
    return normalize([x * na + y * nb for x, y in zip(a, b, strict=True)])


def name_key(name: str) -> str:
    """The comparison form of a name: normalized words without spaces («هیچ‌کس», «Hich Kas»
    and «hichkas» are one key in their script)."""
    return "".join(tokens(name))


def name_keys(names: Iterable[str]) -> list[str]:
    out: list[str] = []
    for name in names:
        key = name_key(name)
        if len(key) >= 2 and key not in _NOT_NAMES and key not in out:
            out.append(key)
    return out


def overlap(a: Iterable[str], b: Iterable[str]) -> float:
    """Jaccard of two name-key sets."""
    left, right = set(a), set(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def time_proximity(a: datetime, b: datetime, cfg: IntelligenceConfig) -> float:
    hours = abs((a - b).total_seconds()) / 3600
    if hours <= cfg.time_full_hours:
        return 1.0
    if hours >= cfg.window_hours:
        return 0.0
    return 1 - (hours - cfg.time_full_hours) / (cfg.window_hours - cfg.time_full_hours)


def categories_compatible(a: Iterable[str], b: Iterable[str], cfg: IntelligenceConfig) -> bool:
    """Both have rule categories → they must share one (``other`` says nothing)."""
    if not cfg.require_shared_category:
        return True
    left = {c for c in a if c != "other"}
    right = {c for c in b if c != "other"}
    return not left or not right or bool(left & right)


@dataclass(frozen=True, slots=True)
class EventMatch:
    cosine: float
    names: float
    time: float
    score: float
    same_event: bool

    def as_dict(self) -> dict[str, float | bool]:
        return {
            "cosine": round(self.cosine, 4),
            "names": round(self.names, 3),
            "time": round(self.time, 3),
            "score": round(self.score, 4),
            "same_event": self.same_event,
        }


def match(
    *,
    vector: Sequence[float],
    names: Iterable[str],
    categories: Iterable[str],
    when: datetime,
    centroid: Sequence[float],
    event_names: Iterable[str],
    event_categories: Iterable[str],
    event_time: datetime,
    cfg: IntelligenceConfig,
) -> EventMatch:
    cos = cosine(vector, centroid)
    shared = overlap(names, event_names)
    near = time_proximity(when, event_time, cfg)
    weights = cfg.score_weights
    total = sum(weights.values()) or 1.0
    score = (
        weights.get("cosine", 0) * cos
        + weights.get("names", 0) * shared
        + weights.get("time", 0) * near
    ) / total
    same = (
        near > 0
        and cos >= cfg.min_cosine
        and (cos >= cfg.strong_cosine or shared >= cfg.min_name_overlap)
        and categories_compatible(categories, event_categories, cfg)
    )
    return EventMatch(cos, shared, near, score, same)


def best_match[T](scored: Iterable[tuple[T, EventMatch]]) -> tuple[T, EventMatch] | None:
    """The same-event candidate with the highest score (None when none is the same event)."""
    best: tuple[T, EventMatch] | None = None
    for candidate, found in scored:
        if found.same_event and (best is None or found.score > best[1].score):
            best = (candidate, found)
    return best
