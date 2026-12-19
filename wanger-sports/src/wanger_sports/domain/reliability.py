"""A suggested change to a source's reliability (Phase 6, spec C10). Pure.

Only a suggestion, shown to the admins in /sources: ``reliability_score`` is a human's decision
in config/sources.yaml and the code never changes it (CLAUDE.md). The input is what humans and
the checks did with the source's items in the last 30 days.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

MIN_DECIDED = 10  # too few decisions → no suggestion


@dataclass(frozen=True, slots=True)
class Suggestion:
    delta: int
    reason_fa: str


def suggest(reliability: int, outcomes: Mapping[str, int]) -> Suggestion | None:
    published = outcomes.get("published", 0) + outcomes.get("merged", 0)
    rejected = outcomes.get("rejected", 0)
    decided = published + rejected
    if decided < MIN_DECIDED:
        return None
    share = rejected / decided
    if share >= 0.3 and reliability > 20:
        return Suggestion(-10, f"{round(share * 100)}٪ خبرهایش را ادمین رد کرده")
    if rejected == 0 and published >= 2 * MIN_DECIDED and reliability < 80:
        return Suggestion(+5, "هیچ خبرش رد نشده")
    return None
