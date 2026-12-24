"""The «📌 وضعیت» line (spec §5; REWRITE / SUMMARIZE / SMART only). Pure and conservative:

- rumour words in the source → «شایعه» (a rumour is never published as news — golden rule 1)
- hedging words → at most «گزارش»
- «رسمی» / «تأییدشده» need an official-source registry and independent sources (Phase 2/3), so
  Phase 1 never shows them: an AI verdict is capped at «گزارش»
- Phase 2 (D-20): the cap is the source's reliability — only an ``official`` source can show
  «رسمی», a ``low`` one at most «تأییدنشده»; «تأییدشده» still needs Phase 3
- no verdict / unsure → «تأییدنشده»

Golden rule 10 lives here too: a stream count or a chart position in an AI text needs its source
and time, so ``has_stream_numbers`` sends it to a human (channel posts and articles alike).
"""

from __future__ import annotations

import re

from wanger_rapnews.enums import Reliability, Verification
from wanger_rapnews.processing.classify import Classification

#: the review reason of golden rule 10 (Persian label in bot/texts.py)
STREAM_NUMBERS = "stream_numbers"
_NUMBER_CATEGORIES = frozenset({"streaming", "chart"})
_DIGIT = re.compile(r"[0-9۰-۹٠-٩]")


def has_stream_numbers(classification: Classification, text: str) -> bool:
    """The source is about streams or charts and the AI text has a number: a human checks
    that the number is the source's and says when it was counted (golden rule 10)."""
    return bool(_NUMBER_CATEGORIES & set(classification.categories)) and bool(_DIGIT.search(text))


#: strongest first: a verdict is lowered to the cap, never raised
_ORDER = (
    Verification.OFFICIAL,
    Verification.CONFIRMED,
    Verification.REPORTED,
    Verification.UNVERIFIED,
)


def cap_for(reliability: Reliability | str | None) -> Verification:
    """Phase 2 (D-20): the strongest line a source of this reliability can get by itself.
    «تأییدشده» needs independent sources (Phase 3), so no single source reaches it; only the
    artist's / label's own channel can be «رسمی»."""
    match Reliability(reliability) if reliability else Reliability.MEDIUM:
        case Reliability.OFFICIAL:
            return Verification.OFFICIAL
        case Reliability.LOW:
            return Verification.UNVERIFIED
        case _:
            return Verification.REPORTED


def decide(
    classification: Classification,
    ai_verdict: Verification | None,
    *,
    cap: Verification = Verification.REPORTED,
) -> Verification:
    """``cap`` (Phase 2): the source's reliability cap (``cap_for``); the default is Phase 1's
    fixed cap. The AI's verdict can only be lowered, never raised: CONFIRMED needs independent
    sources (Phase 3), so from one source it is REPORTED."""
    if classification.rumor or ai_verdict is Verification.RUMOR:
        return Verification.RUMOR
    # Phase 3: «متناقض» is about several sources (processing/claims.py); one text that says
    # its reports disagree is simply not verified
    if ai_verdict in (None, Verification.UNVERIFIED, Verification.CONFLICTING):
        return Verification.UNVERIFIED
    if ai_verdict is Verification.CONFIRMED or (
        classification.hedge and ai_verdict is Verification.OFFICIAL
    ):
        ai_verdict = Verification.REPORTED
    limit = Verification.REPORTED if cap is Verification.CONFIRMED else cap
    if _ORDER.index(ai_verdict) < _ORDER.index(limit):
        return limit
    return ai_verdict
