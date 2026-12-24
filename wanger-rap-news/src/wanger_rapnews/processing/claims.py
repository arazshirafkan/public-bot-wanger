"""Claim → Evidence → Source → Confidence (spec §11 Phase 3; docs/DECISIONS.md D-32, D-33). Pure.

A claim is one checkable statement about an event: a kind (``release``) and a slot
(``happened``, ``date``, ``number`` …). Each item of the event that states it gives evidence: a
verbatim quote of THAT item, the value it gives, whether it supports or denies it, and whether
the item itself calls it a rumour. The status of a claim comes from its evidence and the
independence of its sources — never from the AI and never from one source's priority:

- ⚠️ conflicting: independent origins disagree — one says it happened, another denies it; or
  they give different dates / numbers written the same way (``20 December`` / ``21 December``).
  Free-text values (titles, names, places) in different words are kept as versions for the
  admins, not called a conflict: a spelling or a translation is not a contradiction. The bot
  never picks a winner: a human decides (golden rule 11).
- 🟢 official: the artist's / label's own channel or site (reliability ``official``) states it.
- 🔵 confirmed: at least ``confirm_min_origins`` independent origins, each at least
  ``confirm_min_reliability``, state it (spec: "priority alone confirms nothing").
- 🟡 reported: one origin above ``low`` states it.
- 🟠 rumor: the only support calls itself a rumour (golden rule 1).
- 🔴 unverified: anything else (golden rule 11).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.enums import ClaimSlot, Reliability, Stance, Verification
from wanger_rapnews.processing.independence import rank
from wanger_rapnews.processing.normalize import normalize

#: slots whose values are compared (digits written the same way); the rest are versions
COMPARED_SLOTS = frozenset({ClaimSlot.DATE, ClaimSlot.NUMBER})
#: the confidence band of each status (0–100, explainable: shown in /event)
CONFIDENCE = {
    Verification.OFFICIAL: 95,
    Verification.CONFIRMED: 85,
    Verification.REPORTED: 65,
    Verification.CONFLICTING: 40,
    Verification.RUMOR: 30,
    Verification.UNVERIFIED: 20,
}
#: the lines an event can raise a post's line to (never down, never to a rumour)
_UPGRADES = (Verification.OFFICIAL, Verification.CONFIRMED, Verification.REPORTED)
_LETTERS = re.compile(r"[^\W\d_]+")
_NUMBERS = re.compile(r"\d+")


def claim_key(kind: str, slot: str) -> str:
    return f"{kind}:{slot}"


def _script(word: str) -> str:
    code = ord(word[0])
    if 0x0600 <= code <= 0x06FF or 0x0750 <= code <= 0x077F or 0xFB50 <= code <= 0xFEFF:
        return "ar"  # Persian / Arabic script
    if 0x0400 <= code <= 0x04FF:
        return "cy"
    return "la"


def value_key(value: str | None) -> str | None:
    """``script|words|digits`` of a value — the comparison form (None: no value). Two dates or
    numbers are compared only when their script and words are the same."""
    if not value or not value.strip():
        return None
    text = normalize(value)
    words = sorted(set(_LETTERS.findall(text)))
    digits = _NUMBERS.findall(text)
    script = _script(words[0]) if words else "num"
    return f"{script}|{' '.join(words)}|{' '.join(digits)}"[:300]


def _comparable(a: str, b: str) -> bool:
    sa, wa, da = a.split("|", 2)
    sb, wb, db = b.split("|", 2)
    return sa == sb and wa == wb and bool(da) and bool(db)


@dataclass(frozen=True, slots=True)
class Proof:
    """One piece of evidence, with the origin its item belongs to."""

    member_id: int
    origin: int
    reliability: Reliability
    stance: Stance
    value_key: str | None
    hedged: bool


@dataclass(frozen=True, slots=True)
class ClaimVerdict:
    status: Verification
    confidence: int
    #: independent origins that state it (not hedged, not denying)
    origins: int
    #: the claim's versions: value key → origins giving it
    versions: dict[str, list[int]] = field(default_factory=dict)
    why: str = ""


def _speaker(proofs: Sequence[Proof]) -> Proof:
    """The most reliable item of an origin speaks for it."""
    return min(proofs, key=lambda p: (rank(p.reliability), p.member_id))


def verdict(
    slot: ClaimSlot | str, proofs: Iterable[Proof], cfg: IntelligenceConfig
) -> ClaimVerdict:
    by_origin: dict[int, list[Proof]] = {}
    for proof in proofs:
        by_origin.setdefault(proof.origin, []).append(proof)
    if not by_origin:
        return ClaimVerdict(Verification.UNVERIFIED, CONFIDENCE[Verification.UNVERIFIED], 0)
    speakers = {origin: _speaker(items) for origin, items in by_origin.items()}
    supports = {o: p for o, p in speakers.items() if p.stance is Stance.SUPPORTS}
    denies = {o: p for o, p in speakers.items() if p.stance is Stance.DENIES}
    stated = {o: p for o, p in supports.items() if not p.hedged}
    versions: dict[str, list[int]] = {}
    for origin, proof in sorted(stated.items()):
        if proof.value_key:
            versions.setdefault(proof.value_key, []).append(origin)

    def done(status: Verification, why: str) -> ClaimVerdict:
        return ClaimVerdict(status, CONFIDENCE[status], len(stated), versions, why)

    if supports and denies:
        return done(Verification.CONFLICTING, "denied")
    if ClaimSlot(slot) in COMPARED_SLOTS:
        keys = list(versions)
        for i, a in enumerate(keys):
            if any(_comparable(a, b) for b in keys[i + 1 :]):
                return done(Verification.CONFLICTING, "values")
    if not supports:
        return done(Verification.UNVERIFIED, "only denials" if denies else "no support")
    if any(Reliability(p.reliability) is Reliability.OFFICIAL for p in stated.values()):
        return done(Verification.OFFICIAL, "official source")
    floor = rank(cfg.confirm_min_reliability)
    strong = [p for p in stated.values() if rank(p.reliability) <= floor]
    if len(strong) >= cfg.confirm_min_origins:
        return done(Verification.CONFIRMED, f"{len(strong)} independent sources")
    if any(Reliability(p.reliability) is not Reliability.LOW for p in stated.values()):
        return done(Verification.REPORTED, "one source")
    if not stated:
        return done(Verification.RUMOR, "called a rumour")
    return done(Verification.UNVERIFIED, "low-reliability sources only")


@dataclass(frozen=True, slots=True)
class EventLine:
    line: Verification | None
    conflicts: tuple[str, ...]
    main: str | None


def event_line(claims: Sequence[tuple[str, bool, Verification]]) -> EventLine:
    """The event's status line from its claims ``(claim_key, main, status)``: any conflict
    wins; otherwise the main claim's status (the first claim when none is marked main)."""
    conflicts = tuple(sorted(k for k, _, s in claims if s is Verification.CONFLICTING))
    if conflicts:
        return EventLine(Verification.CONFLICTING, conflicts, None)
    if not claims:
        return EventLine(None, (), None)
    main = next((c for c in claims if c[1]), claims[0])
    return EventLine(main[2], (), main[0])


def raised(
    current: Verification | str | None, event: Verification | str | None, origins: int
) -> Verification:
    """``upgraded`` with a second independent origin only: one item never raises its own line
    above what ``decide()`` gave it (the AI's own verdict on that very text) — the event's
    main claim must be stated by more than one origin."""
    if origins <= 1:
        return Verification(current) if current else Verification.UNVERIFIED
    return upgraded(current, event)


def upgraded(current: Verification | str | None, event: Verification | str | None) -> Verification:
    """The line a post shows: its own, raised (never lowered) by its event's line — to
    «رسمی», «تأییدشده» or «گزارش» only. A conflict is not a line: it goes to a human."""
    own = Verification(current) if current else Verification.UNVERIFIED
    if event is None:
        return own
    better = Verification(event)
    if better not in _UPGRADES:
        return own
    if own not in _UPGRADES or _UPGRADES.index(better) < _UPGRADES.index(own):
        return better
    return own
