"""Language detection without a model: script first, then common function words (Latin script).

Good enough to route and label items; the source's configured language is the fallback.
"""

from __future__ import annotations

import re

from wanger_sports.domain.text import detect_language as detect_script

_WORD = re.compile(r"[a-zà-ÿ']+")
_COMMON = {
    "en": "the and of to in is for on with at by from his her their after as has have will was "
    "be are this that over against",
    "es": "el la los las de del y en por para con que se su al una un es",
    "fr": "le la les des du de et en pour avec que sur au aux une un est",
    "de": "der die das und den dem des mit von für ist ein eine auf im zu",
    "it": "il lo la gli le di del della e per con che un una è al nel",
    "pt": "o a os as de do da dos das e em por para com que um uma no na",
}
STOPWORDS: dict[str, frozenset[str]] = {k: frozenset(v.split()) for k, v in _COMMON.items()}
#: at least this many function words, and a clear lead over the runner-up
MIN_HITS = 2


def detect_language(text: str, fallback: str) -> str:
    script = detect_script(text)
    if script in ("fa", "ar"):
        return script
    if script is None:
        return fallback
    words = _WORD.findall(text.lower())
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in STOPWORDS.items()}
    best, hits = max(scores.items(), key=lambda item: item[1])
    runner_up = max((v for k, v in scores.items() if k != best), default=0)
    if hits >= MIN_HITS and hits > runner_up:
        return best
    return fallback if fallback not in ("fa", "ar") else "en"
