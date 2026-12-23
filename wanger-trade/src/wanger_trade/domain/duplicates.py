"""Duplicate detection rules, levels 1 and 2 (pure functions, no AI).

Level 1 (exact): the same URL / canonical URL (scheme-less ``url_key``) or the same content hash.
Level 2 (near), two independent signals, each strict:
  a) text: SimHash prefilter (Hamming distance) then token-set Jaccard on title + text;
  b) title: rapidfuzz ``ratio`` on the normalized titles (word order matters).
Market headlines are formulaic, so a high ratio alone is dangerous: "Gold rises 2% …" and "Gold
falls 2% …", or "EURUSD rises …" and "GBPUSD rises …", differ in one word. Both levels therefore
also demand the SAME numbers (with sign and unit: +0.2% ≠ -0.2%, 5m ≠ 5bn) and the same
direction; and two titles where each side has a word of its own (a replacement, not just an
addition) are different news. A missed copy costs one extra post; a wrong one hides news.
The same EVENT told in other words is not a duplicate but a story (domain/stories.py).
"""

from __future__ import annotations

from collections.abc import Iterable

from rapidfuzz import fuzz

from wanger_trade.config.models import DedupConfig

#: Below this many words, identical text is too generic to call two items "the same".
EXACT_TEXT_MIN_TOKENS = 3


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_UP = _words(
    "rise rises rising rose up higher gain gains gained surge surges surged jump jumps jumped "
    "soar soars soared climb climbs climbed rally rallies rallied increase increases increased "
    "hike hikes raise raises raised beat beats inflow inflows رشد صعود افزایش جهش"
)
_DOWN = _words(
    "fall falls falling fell down lower drop drops dropped slide slides slid slip slips slipped "
    "plunge plunges plunged tumble tumbles tumbled sink sinks sank decline declines declined "
    "decrease decreases decreased cut cuts miss misses missed outflow outflows "
    "کاهش افت سقوط ریزش"
)
_NEGATION = _words("no not never without denies deny denied halts rejects نه نیست نمی رد")
#: words that may differ between two copies of one headline
_FILLER = _words(
    "a an the in on at of to for and as by with after amid from its is are be has have s "
    "reports report says said update breaking new که و در به از با برای را این شد است"
)


def direction(words: Iterable[str]) -> tuple[bool, bool, bool]:
    """(says up, says down, says no)."""
    own = set(words)
    return bool(own & _UP), bool(own & _DOWN), bool(own & _NEGATION)


def numbers(words: Iterable[str]) -> frozenset[str]:
    return frozenset(w for w in words if any(ch.isdigit() for ch in w))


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
    if (set(wa) - set(wb) - _FILLER) and (set(wb) - set(wa) - _FILLER):
        return None  # a word was replaced (another asset, bank, month …), not just added
    ratio = float(fuzz.ratio(a, b))
    return ratio if ratio >= cfg.title_min_ratio else None
