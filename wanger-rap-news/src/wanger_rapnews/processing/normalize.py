"""Persian normalization for comparison (spec §7). Pure; never used for display.

- ي / ى / ئ → ی, ك → ک (and ة ۀ → ه, أ إ ٱ آ → ا, ؤ → و) so the same word always compares equal;
  Russian ё → е (Phase 2)
- Persian, Arabic-Indic and ASCII digits → ASCII digits
- ZWNJ: two forms are produced, joined (``می‌رود`` → ``میرود``) and split (``می رود``), because
  writers use both; keyword matching tries both, hashing uses the joined form
- tatweel (ـ), diacritics, control and invisible characters are removed
- emoji, symbols and links are dropped (comparison only)
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

ZWNJ = "\u200c"
_LETTERS = str.maketrans(
    {
        "\u064a": "\u06cc",  # ي → ی
        "\u0649": "\u06cc",  # ى → ی
        "\u0626": "\u06cc",  # ئ → ی
        "\u0643": "\u06a9",  # ك → ک
        "\u0629": "\u0647",  # ة → ه
        "\u06c0": "\u0647",  # ۀ → ه
        "\u0623": "\u0627",  # أ → ا
        "\u0625": "\u0627",  # إ → ا
        "\u0671": "\u0627",  # ٱ → ا
        "\u0622": "\u0627",  # آ → ا
        "\u0624": "\u0648",  # ؤ → و
        "\u0451": "\u0435",  # ё → е (Phase 2, D-26: Russian writers use both)
        "\u0401": "\u0415",  # Ё → Е
    }
)
_DIGITS = str.maketrans(
    "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"
    "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669",
    "01234567890123456789",
)
#: harakat, superscript alef, Quranic marks, tatweel
_DIACRITICS = re.compile("[\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")
#: zero-width and direction marks (not ZWNJ, handled separately), BOM, soft hyphen
_INVISIBLE = re.compile("[\u200b\u200d\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff\u00ad]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_URL = re.compile(r"(?:https?://|www\.|(?<![\w@])t\.me/)\S+", re.IGNORECASE)
_WORD = re.compile(r"\w+")


def _drop_symbols(text: str) -> str:
    """Emoji and other symbols (Unicode categories S*), variation selectors, skin tones."""
    return "".join(
        " " if unicodedata.category(ch).startswith("S") or 0xFE00 <= ord(ch) <= 0xFE0F else ch
        for ch in text
    )


def normalize(text: str, *, zwnj: str = "", fold: bool = True) -> str:
    """The comparison form. ``zwnj``: what a ZWNJ becomes ("" joined, " " split); ``fold``
    False keeps the letter case (D-63: which words a text writes capitalised)."""
    text = unicodedata.normalize("NFKC", text)
    text = _CONTROL.sub(" ", text)
    text = _URL.sub(" ", text)
    text = text.translate(_LETTERS).translate(_DIGITS)
    text = _DIACRITICS.sub("", text)
    text = _INVISIBLE.sub("", text)
    text = text.replace(ZWNJ, zwnj)
    text = _drop_symbols(text)
    if fold:
        text = text.casefold()
    return " ".join(text.split())


def tokens(text: str, *, zwnj: str = "", drop: Iterable[str] = ()) -> list[str]:
    """Words of the comparison form. ``drop``: words to ignore (the channel's own @username —
    every post of a channel carries it, so it says nothing about the news)."""
    dropped = {d.casefold() for d in drop if d}
    return [w for w in _WORD.findall(normalize(text, zwnj=zwnj)) if w not in dropped]
