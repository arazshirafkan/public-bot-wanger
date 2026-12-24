"""Diss / beef intelligence (spec §11 Phase 4; docs/DECISIONS.md D-41). Pure.

A diss exists only where a source SAYS so: an event with a claim of kind ``diss`` or ``beef``
(each with its verbatim quote, D-32). Similar texts, a song's title, an earlier beef or the AI's
impression never make one. Its status is «تأییدشده» only when that claim's own line is in
``disses.confirm_lines`` (official or confirmed by default); otherwise it is «تأییدنشده»
(Unconfirmed) — however sure one source sounds.

Who dissed whom comes from the same claims: the event's main artist, and the other side from
the claim's ``target`` value (a name inside its quote) or an artist the text names as the
target. When the text does not name a side, the side stays empty: never filled by a guess.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from wanger_rapnews.config.models import DissesConfig
from wanger_rapnews.enums import Category, ClaimKind, ClaimSlot, DissKind, DissStatus

DISS_CLAIM_KINDS = (ClaimKind.DISS.value, ClaimKind.BEEF.value)


@dataclass(frozen=True, slots=True)
class ClaimLine:
    kind: str
    slot: str
    status: str
    origins: int
    #: the value it gives (the target's name for the ``target`` slot)
    value: str | None = None


def diss_claim(claims: Sequence[ClaimLine]) -> ClaimLine | None:
    """The claim a diss stands on: its ``happened`` claim, else its strongest diss / beef claim."""
    found = [c for c in claims if c.kind in DISS_CLAIM_KINDS]
    if not found:
        return None
    happened = [c for c in found if c.slot == ClaimSlot.HAPPENED.value]
    pool = happened or found
    return max(pool, key=lambda c: (c.kind == ClaimKind.DISS.value, c.origins))


def diss_kind(claims: Sequence[ClaimLine], categories: Sequence[str]) -> DissKind | None:
    kinds = {c.kind for c in claims}
    if ClaimKind.DISS.value in kinds:
        if Category.DISS_RESPONSE.value in categories:
            return DissKind.DISS_RESPONSE  # the text itself calls it an answer (rule words)
        return DissKind.DISS
    if ClaimKind.BEEF.value in kinds:
        return DissKind.BEEF
    return None


def diss_status(line: str | None, cfg: DissesConfig) -> DissStatus:
    confirm = {v.value for v in cfg.confirm_lines}
    return DissStatus.CONFIRMED if line in confirm else DissStatus.UNCONFIRMED


def target_names(claims: Sequence[ClaimLine]) -> list[str]:
    """The other side as the claims name it (``target`` values, inside their quotes)."""
    return [
        c.value
        for c in claims
        if c.kind in DISS_CLAIM_KINDS and c.slot == ClaimSlot.TARGET.value and c.value
    ]
