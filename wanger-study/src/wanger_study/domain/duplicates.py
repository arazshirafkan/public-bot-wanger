"""Duplicate detection rules, levels 1 and 2 (pure functions, no AI).

Level 1 (exact): the same URL / canonical URL (scheme-less ``url_key``) or the same content hash.
Level 2 (near), two independent signals, each strict:
  a) text: SimHash prefilter (Hamming distance) then token-set Jaccard on title + text;
  b) title: rapidfuzz ``ratio`` on the normalized titles (word order matters).
Headlines about opportunities are formulaic, so a high ratio alone is dangerous: "Applications for
X open" and "Applications for X close", or the calls of 2026 and 2027, differ in one word. Both
levels therefore also demand the SAME numbers and the same direction, and titles where each side
has a word of its own (a replacement, not just an addition) are different news. A missed copy costs
one extra post; a wrong one hides news.
``same_opportunity`` is the opposite question: two headlines that differ only in their dates. When
their deadlines differ too, a deadline may have changed, and that is the owner's decision.
Level 3 (same event, clustering) belongs to Phase 3.
"""

from __future__ import annotations

from collections.abc import Iterable

from rapidfuzz import fuzz

from wanger_study.config.models import DedupConfig

#: Below this many words, identical text is too generic to call two items "the same".
EXACT_TEXT_MIN_TOKENS = 3


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_OPENS = _words(
    "open opens opened opening reopen reopens reopened launch launches launched start starts "
    "started resume resumes resumed introduce introduces introduced extend extends extended "
    "increase increases increased raise raises raised باز آغاز شروع تمدید افزایش"
)
_CLOSES = _words(
    "close closes closed closing end ends ended suspend suspends suspended cancel cancels "
    "cancelled canceled postpone postpones postponed withdraw withdraws withdrawn stop stops "
    "stopped cut cuts reduce reduces reduced decrease decreases decreased بسته پایان لغو تعلیق کاهش"
)
_NEGATION = _words("no not never without denies deny denied rejects نه نیست نمی رد بدون")
#: words that may differ between two copies of one headline
_FILLER = _words(
    "a an the in on at of to for and as by with after from its is are be has have s now "
    "reports report says said update new که و در به از با برای را این شد است"
)
_MONTHS = _words(
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sept sep oct nov dec januar februar märz mai juni juli oktober "
    "dezember gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre "
    "novembre dicembre"
)


def direction(words: Iterable[str]) -> tuple[bool, bool, bool]:
    """(something opens or grows, something closes or shrinks, says no)."""
    own = set(words)
    return bool(own & _OPENS), bool(own & _CLOSES), bool(own & _NEGATION)


def numbers(words: Iterable[str]) -> frozenset[str]:
    return frozenset(w for w in words if any(ch.isdigit() for ch in w))


def replaced_words(a: Iterable[str], b: Iterable[str]) -> bool:
    """Each side has a word of its own: something was replaced, not just added."""
    wa, wb = set(a) - _FILLER, set(b) - _FILLER
    return bool(wa - wb) and bool(wb - wa)


def same_text(a: set[str], b: set[str], cfg: DedupConfig) -> float | None:
    """Token-set Jaccard if it reaches the threshold (and the numbers agree), else None."""
    if not a or not b:
        return None
    if cfg.near_duplicate_same_numbers and numbers(a) != numbers(b):
        return None
    if direction(a) != direction(b):
        return None
    jaccard = len(a & b) / len(a | b)
    return jaccard if jaccard >= cfg.near_duplicate_min_jaccard else None


def same_title(a: str, b: str, cfg: DedupConfig) -> float | None:
    """rapidfuzz ratio (0–100) of two normalized titles if it reaches the threshold."""
    wa, wb = a.split(), b.split()
    if len(wa) < cfg.title_min_tokens or len(wb) < cfg.title_min_tokens:
        return None
    if numbers(wa) != numbers(wb):
        return None
    if direction(wa) != direction(wb):
        return None
    if replaced_words(wa, wb):
        return None  # another university, country, level …
    ratio = float(fuzz.ratio(a, b))
    return ratio if ratio >= cfg.title_min_ratio else None


def undated(title_key: str) -> str:
    """The headline without its numbers and month names."""
    return " ".join(
        w for w in title_key.split() if w not in _MONTHS and not any(ch.isdigit() for ch in w)
    )


def same_opportunity(a: str, b: str, cfg: DedupConfig) -> bool:
    """Two ``undated`` headlines that name the same thing."""
    wa, wb = a.split(), b.split()
    if len(wa) < cfg.title_min_tokens or len(wb) < cfg.title_min_tokens:
        return False
    return not replaced_words(wa, wb) and fuzz.ratio(a, b) >= cfg.title_min_ratio
