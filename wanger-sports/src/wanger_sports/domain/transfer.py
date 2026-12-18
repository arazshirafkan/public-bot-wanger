"""Transfer levels (spec C6) — a rumour never becomes official (spec A6).

The AI proposes a level with a verbatim evidence sentence. This module only LOWERS it: a level
stands only when its evidence sentence carries the words of that level and no hedging words.
"official" also needs an announcement word ("announced", "completed", "signed" …). An official
transfer is ``transfer``; anything below is ``transfer_rumor`` (which a human reviews, spec C9).
"""

from __future__ import annotations

from dataclasses import dataclass

from wanger_sports.domain.enums import EventType
from wanger_sports.domain.keywords import KeywordMatcher
from wanger_sports.domain.summary import TRANSFER_LEVELS
from wanger_sports.domain.text import normalize_for_match

#: words that make a sentence uncertain, whatever else it says
HEDGES = KeywordMatcher(
    [
        "could", "might", "may", "would", "interested", "interest", "linked", "considering",
        "consider", "reportedly", "reports", "reported", "rumour", "rumor", "rumoured", "rumored",
        "speculation", "eyeing", "monitoring", "target", "targets", "wants", "keen", "set to",
        "close to", "expected to", "in talks", "talks", "negotiations", "bid", "offer",
        "according to", "understood", "believed", "sources",
        "احتمال", "احتمالا", "شایعه", "گزارش", "علاقه", "مذاکره", "پیشنهاد",
    ]
)  # fmt: skip
#: what each level needs in its evidence sentence
NEEDS = {
    "official": KeywordMatcher(
        [
            "officially", "official", "announced", "announces", "confirmed", "confirms",
            "completed", "completes", "signed", "signs", "has joined", "joins", "unveiled",
            "رسما", "رسمی", "اعلام کرد", "قرارداد امضا", "به خدمت گرفت", "پیوست",
        ]
    ),
    "agreement": KeywordMatcher(
        [
            "agreed", "agreement", "agree", "deal", "terms", "here we go", "medical",
            "توافق", "تست پزشکی",
        ]
    ),
    "strong_report": KeywordMatcher(
        ["advanced", "close to", "set to", "verge", "edging", "nearing", "final stages", "نزدیک"]
    ),
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class TransferCheck:
    level: str
    event_type: EventType
    lowered_from: str | None  # the AI's level, when it was lowered


def _supports(level: str, evidence: str) -> bool:
    if level == "rumor":
        return True
    text = normalize_for_match(evidence)
    if not text:
        return False
    if level == "official" and HEDGES.find(text):
        return False
    return bool(NEEDS[level].find(text))


def check(proposed: str, evidence: str) -> TransferCheck:
    """The strongest level, up to the AI's, that the evidence sentence supports."""
    start = TRANSFER_LEVELS.index(proposed) if proposed in TRANSFER_LEVELS else 0
    level = "rumor"
    for candidate in reversed(TRANSFER_LEVELS[: start + 1]):
        if _supports(candidate, evidence):
            level = candidate
            break
    event = EventType.TRANSFER if level == "official" else EventType.TRANSFER_RUMOR
    return TransferCheck(level, event, proposed if level != proposed else None)


LEVEL_FA = {
    "rumor": "🔴 شایعه",
    "strong_report": "🟡 گزارش قوی",
    "agreement": "🟢 توافق",
    "official": "🔵 رسمی",
}
