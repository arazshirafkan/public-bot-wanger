"""Duplicate detection rules, levels 1 and 2 (pure functions, no AI).

Level 1 (exact): the same URL / canonical URL (scheme-less ``url_key``) or the same content hash.
Level 2 (near), two independent signals, each strict:
  a) text: SimHash prefilter (Hamming distance) then token-set Jaccard on title + text;
  b) title: rapidfuzz ``ratio`` on the normalized titles (word order matters: "Sony sues
     Tencent" is not "Tencent sues Sony" — ``token_sort_ratio`` would call them equal).
Both also demand the SAME numbers: "sells 2 million" vs "sells 3 million", or "delayed to
2027" vs "to 2028", are different news, never duplicates.
A short text or title with one word swapped for an unlike one ("Fable will launch on …" vs "Halo
will launch on …") is another game's news, not a copy.
Level 3 (same event) is domain/stories.py.
"""

from __future__ import annotations

from collections.abc import Iterable

from rapidfuzz import fuzz

from wanger_gaming.config.models import DedupConfig

#: Below this many words, identical text is too generic to call two items "the same".
EXACT_TEXT_MIN_TOKENS = 3


def numbers(words: Iterable[str]) -> frozenset[str]:
    return frozenset(w for w in words if any(ch.isdigit() for ch in w))


#: Longer texts do not repeat each other word for word by accident.
SHORT_TEXT = 40


def swapped(a: Iterable[str], b: Iterable[str]) -> bool:
    """Both have a word of their own that is no other spelling of the other's."""
    only_a, only_b = set(a) - set(b), set(b) - set(a)
    if not only_a or not only_b:
        return False
    few, many = sorted((only_a, only_b), key=len)
    joined = {"".join(many)}  # "round-up" / "roundup"
    return any(max(fuzz.ratio(w, m) for m in many | joined) < 60 for w in few)


def same_text(a: set[str], b: set[str], cfg: DedupConfig) -> float | None:
    """Token-set Jaccard if it reaches the threshold (and the numbers agree), else None."""
    if not a or not b:
        return None
    if cfg.near_duplicate_same_numbers and numbers(a) != numbers(b):
        return None
    if min(len(a), len(b)) < SHORT_TEXT and swapped(a, b):
        return None
    jaccard = len(a & b) / len(a | b)
    return jaccard if jaccard >= cfg.near_duplicate_min_jaccard else None


def same_title(a: str, b: str, cfg: DedupConfig) -> float | None:
    """rapidfuzz ratio (0–100) of two normalized titles if it reaches the threshold."""
    wa, wb = a.split(), b.split()
    if len(wa) < cfg.title_min_tokens or len(wb) < cfg.title_min_tokens:
        return None
    if numbers(wa) != numbers(wb) or swapped(wa, wb):
        return None
    ratio = float(fuzz.ratio(a, b))
    return ratio if ratio >= cfg.title_min_ratio else None
