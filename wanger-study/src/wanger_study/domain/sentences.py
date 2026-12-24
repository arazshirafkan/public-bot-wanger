"""Splitting a source's text into sentences without breaking dates, times or abbreviations."""

from __future__ import annotations

import re
from collections.abc import Sequence

Span = tuple[int, int]

_BREAK = re.compile(r"\n+|(?<=[.!?؟…])[\"'”’)\]]*\s+")
_ABBREVIATION = re.compile(
    r"(?:\b(?:[A-Za-z]|e\.g|i\.e|a\.m|p\.m|ph\.d|dr|prof|mr|mrs|ms|st|no|vs|approx|incl|jan|feb|"
    r"mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)|(?<![\w.,])\d{1,2})\.$",
    re.IGNORECASE,
)


def split_spans(text: str, protected: Sequence[Span] = ()) -> list[Span]:
    """Sentence spans (start, end) in order. A break inside a ``protected`` span is ignored."""
    spans: list[Span] = []
    start = 0
    for match in _BREAK.finditer(text):
        cut = match.start()
        if any(a < match.end() and cut < b for a, b in protected):
            continue
        if "\n" not in match.group(0) and _ABBREVIATION.search(text[start:cut]):
            continue
        if text[start:cut].strip():
            spans.append((start, cut))
        start = match.end()
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def sentences(text: str) -> list[str]:
    return [text[a:b].strip() for a, b in split_spans(text)]
