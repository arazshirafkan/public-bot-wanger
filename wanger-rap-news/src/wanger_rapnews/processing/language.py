"""Which language a text is in (Phase 2, docs/DECISIONS.md D-26). Pure, cheap, explainable.

The core's ``detect_language`` (a copy of Wanger News' core, D-01, so it stays unchanged here)
knows Persian, Arabic and "Latin script = English". This bot also has channels in other
languages, and a Russian rap headline is full of Latin stage names ("Новый трек Kanye West и
Travis Scott"), so Cyrillic is recognised first — by its letters, or by the little words of
Russian grammar when Latin names outnumber the Cyrillic letters.
"""

from __future__ import annotations

import re

from wanger_rapnews.core.text import detect_language as script_language

_CYRILLIC = re.compile("[\u0400-\u04ff]")
_LATIN = re.compile(r"[A-Za-z]")
_ARABIC_SCRIPT = re.compile("[\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff\ufe70-\ufeff]")
_WORD = re.compile(r"\w+")

#: letters other Cyrillic languages have and Russian has not, and the other way round
_KAZAKH = re.compile("[әғқңөұүһӘҒҚҢӨҰҮҺ]")
_SERBIAN = re.compile("[ђјљњћџѓќѕЂЈЉЊЋЏЃЌЅ]")
_BELARUSIAN = re.compile("[ўЎ]")
_UKRAINIAN = re.compile("[іїєґІЇЄҐ]")
_RUSSIAN_ONLY = re.compile("[ыэъёЫЭЪЁ]")


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


#: frequent function words: which grammar the sentence follows when its names are Latin
_RUSSIAN_WORDS = _words(
    "и в во не что на с со как а то все он она они его ее её но да к у же за бы по от из "
    "о об для до при про под над без через после это этот эта эти был была были будет "
    "уже еще ещё или ли только также вместе новый новая новое новые нового новую свой "
    "свою своего"
)
_ENGLISH_WORDS = _words(
    "the a an and or of to in on at for with by from is are was were be been has have "
    "had his her their its this that these those new after before about into over"
)


def detect_language(text: str) -> str | None:
    """``fa``, ``ar``, ``en``, ``ru`` (``uk``, ``be``, ``kk``, ``sr``) or None."""
    cyrillic = len(_CYRILLIC.findall(text))
    if not cyrillic:
        return script_language(text)
    if len(_ARABIC_SCRIPT.findall(text)) > cyrillic:
        return script_language(text)  # a Persian text with one Russian word
    if cyrillic >= len(_LATIN.findall(text)) or _russian_grammar(text):
        return _cyrillic_language(text)
    return script_language(text)


def _russian_grammar(text: str) -> bool:
    words = _WORD.findall(text.casefold())
    russian = sum(w in _RUSSIAN_WORDS for w in words)
    english = sum(w in _ENGLISH_WORDS for w in words)
    return russian > english


def _cyrillic_language(text: str) -> str:
    if _KAZAKH.search(text):
        return "kk"
    if _SERBIAN.search(text):
        return "sr"
    if _BELARUSIAN.search(text):
        return "be"
    if len(_UKRAINIAN.findall(text)) > len(_RUSSIAN_ONLY.findall(text)):
        return "uk"
    return "ru"
