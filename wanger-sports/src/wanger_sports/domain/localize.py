"""Checks of a localized (English, Arabic, Turkish) edition (Phase 7). Pure.

The localization translates the guard-checked Persian summary; it must not add anything. A
deterministic check, after the AI: every number in the translation is a number of the source
text or of the checked summary, and the lengths are bounded. Anything else → not published.
"""

from __future__ import annotations

import re

from wanger_sports.domain.text import to_ascii_digits

_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_THOUSANDS = re.compile(r"(?<=\d)[,٬](?=\d{3}\b)")


def numbers(text: str) -> set[str]:
    plain = _THOUSANDS.sub("", to_ascii_digits(text)).replace("٫", ".")
    return {n.replace(",", ".") for n in _NUMBER.findall(plain)}


def check(title: str, summary: str, *, allowed_text: str, max_title: int, max_summary: int) -> str:
    """'' when the translation may be published, else the reason."""
    if not title.strip() or not summary.strip():
        return "empty"
    if len(title) > max_title or len(summary) > max_summary:
        return "too_long"
    extra = numbers(f"{title} {summary}") - numbers(allowed_text)
    if extra:
        return "new_numbers:" + ",".join(sorted(extra))
    return ""
