"""Rule-based classification (spec §5, Phase 1): sensitive topics, rumour and hedge words,
categories, relevance. Pure and explainable: every decision lists the words that caused it.

A keyword is a word (``رپ``), a word prefix (``دستگیر*``) or a phrase (``ضرب و شتم``); it is
normalized like the text (processing/normalize.py) and tried in both ZWNJ forms.
``BUILTIN_SENSITIVE`` is merged into the configured topics, so the YAML file can add words but
never switch a sensitive topic off (golden rule 8).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from wanger_rapnews.config.models import ClassificationConfig
from wanger_rapnews.processing.language import detect_language
from wanger_rapnews.processing.normalize import tokens

BUILTIN_SENSITIVE: dict[str, tuple[str, list[str]]] = {
    "death": (
        "مرگ و درگذشت",
        ["درگذشت*", "فوت", "مرگ*", "کشته*", "قتل*", "خودکشی*", "died", "death*", "killed"],
    ),
    "legal": (
        "بازداشت و مسائل حقوقی",
        [
            "بازداشت*",
            "دستگیر*",
            "زندان*",
            "حبس*",
            "محکوم*",
            "دادگاه*",
            "اعدام*",
            "arrest*",
            "prison*",
            "jail*",
            "sentenc*",
        ],
    ),
    "accusation": (
        "اتهام و خشونت",
        ["اتهام*", "متهم*", "تجاوز*", "آزار*", "accused", "assault*", "abuse*", "harass*"],
    ),
    "medical": (
        "ادعای پزشکی و حادثه",
        ["بیمارستان*", "بستری*", "سرطان*", "سکته*", "اوردوز*", "hospital*", "overdose*"],
    ),
    "personal": (
        "مسائل شخصی",
        ["نام واقعی", "اسم واقعی", "هویت واقعی", "طلاق*", "real name"],
    ),
}

Pattern = tuple[tuple[str, bool], ...]  # (word, is_prefix) …


def compile_keyword(raw: str) -> list[Pattern]:
    """A keyword in both ZWNJ forms (duplicates removed)."""
    out: list[Pattern] = []
    for zwnj in ("", " "):
        words: list[tuple[str, bool]] = []
        for part in raw.strip().split():
            prefix = part.endswith("*")
            sub = tokens(part.rstrip("*"), zwnj=zwnj)
            words.extend((word, prefix and i == len(sub) - 1) for i, word in enumerate(sub))
        pattern = tuple(words)
        if pattern and pattern not in out:
            out.append(pattern)
    return out


def _matches(words: Sequence[str], pattern: Pattern) -> bool:
    size = len(pattern)
    for start in range(len(words) - size + 1):
        for offset, (word, prefix) in enumerate(pattern):
            token = words[start + offset]
            if not (token.startswith(word) if prefix else token == word):
                break
        else:
            return True
    return False


@dataclass(frozen=True, slots=True)
class KeywordSet:
    keywords: tuple[tuple[str, tuple[Pattern, ...]], ...]

    @classmethod
    def of(cls, raw: Iterable[str]) -> KeywordSet:
        seen: dict[str, tuple[Pattern, ...]] = {}
        for keyword in raw:
            if keyword and keyword not in seen:
                seen[keyword] = tuple(compile_keyword(keyword))
        return cls(tuple(seen.items()))

    def found(self, forms: Sequence[Sequence[str]]) -> list[str]:
        return [
            keyword
            for keyword, patterns in self.keywords
            if any(_matches(words, p) for p in patterns for words in forms)
        ]


@dataclass(frozen=True, slots=True)
class Classification:
    sensitive: dict[str, list[str]] = field(default_factory=dict)
    rumor: list[str] = field(default_factory=list)
    hedge: list[str] = field(default_factory=list)
    categories: dict[str, list[str]] = field(default_factory=dict)
    relevance: list[str] = field(default_factory=list)
    relevance_score: int = 0
    language: str | None = None

    @property
    def is_sensitive(self) -> bool:
        return bool(self.sensitive)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sensitive": self.sensitive,
            "rumor": self.rumor,
            "hedge": self.hedge,
            "categories": self.categories,
            "relevance": {"words": self.relevance, "score": self.relevance_score},
            "language": self.language,
        }


class Classifier:
    def __init__(self, cfg: ClassificationConfig) -> None:
        topics: dict[str, tuple[str, list[str]]] = {
            name: (label, list(words)) for name, (label, words) in BUILTIN_SENSITIVE.items()
        }
        for name, topic in cfg.sensitive.items():
            label, words = topics.get(name, (topic.label_fa, []))
            topics[name] = (topic.label_fa or label, words + list(topic.keywords))
        self.labels = {name: label for name, (label, _) in topics.items()}
        self._sensitive = {name: KeywordSet.of(words) for name, (_, words) in topics.items()}
        self._rumor = KeywordSet.of(cfg.rumor)
        self._hedge = KeywordSet.of(cfg.hedge)
        self._categories = {
            str(cat.value): KeywordSet.of(words) for cat, words in cfg.categories.items()
        }
        self._relevance = KeywordSet.of(cfg.relevance)

    def classify(self, text: str) -> Classification:
        forms = [tokens(text, zwnj=""), tokens(text, zwnj=" ")]
        sensitive = {
            name: found for name, ks in self._sensitive.items() if (found := ks.found(forms))
        }
        categories = {
            name: found for name, ks in self._categories.items() if (found := ks.found(forms))
        }
        relevance = self._relevance.found(forms)
        return Classification(
            sensitive=sensitive,
            rumor=self._rumor.found(forms),
            hedge=self._hedge.found(forms),
            categories=categories,
            relevance=relevance,
            relevance_score=min(100, 34 * len(relevance)),
            language=detect_language(text) if text.strip() else None,
        )
