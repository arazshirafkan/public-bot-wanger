"""The «📌 وضعیت» line (spec §5; REWRITE / SUMMARIZE / SMART only). Pure and conservative:

- rumour words in the source → «شایعه» (a rumour is never published as news — golden rule 1)
- hedging words → at most «گزارش»
- «رسمی» / «تأییدشده» need an official-source registry and independent sources (Phase 2/3), so
  Phase 1 never shows them: an AI verdict is capped at «گزارش»
- Phase 2 (D-20): the cap is the source's reliability — only an ``official`` source can show
  «رسمی», a ``low`` one at most «تأییدنشده»; «تأییدشده» still needs Phase 3
- no verdict / unsure → «تأییدنشده»
"""

from __future__ import annotations

from wanger_rapnews.enums import Reliability, Verification
from wanger_rapnews.processing.classify import Classification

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
    if ai_verdict is None or ai_verdict is Verification.UNVERIFIED:
        return Verification.UNVERIFIED
    if ai_verdict is Verification.CONFIRMED or (
        classification.hedge and ai_verdict is Verification.OFFICIAL
    ):
        ai_verdict = Verification.REPORTED
    limit = Verification.REPORTED if cap is Verification.CONFIRMED else cap
    if _ORDER.index(ai_verdict) < _ORDER.index(limit):
        return limit
    return ai_verdict
