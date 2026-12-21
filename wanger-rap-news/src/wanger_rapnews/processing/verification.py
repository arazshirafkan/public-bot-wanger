"""The «📌 وضعیت» line (spec §5; REWRITE / SUMMARIZE / SMART only). Pure and conservative:

- rumour words in the source → «شایعه» (a rumour is never published as news — golden rule 1)
- hedging words → at most «گزارش»
- «رسمی» / «تأییدشده» need an official-source registry and independent sources (Phase 2/3), so
  Phase 1 never shows them: an AI verdict is capped at «گزارش»
- no verdict / unsure → «تأییدنشده»
"""

from __future__ import annotations

from wanger_rapnews.enums import Verification
from wanger_rapnews.processing.classify import Classification

_PHASE_1_CAP = (Verification.OFFICIAL, Verification.CONFIRMED)


def decide(classification: Classification, ai_verdict: Verification | None) -> Verification:
    if classification.rumor or ai_verdict is Verification.RUMOR:
        return Verification.RUMOR
    if ai_verdict is None or ai_verdict is Verification.UNVERIFIED:
        return Verification.UNVERIFIED
    if ai_verdict in _PHASE_1_CAP or classification.hedge:
        return Verification.REPORTED
    return ai_verdict
