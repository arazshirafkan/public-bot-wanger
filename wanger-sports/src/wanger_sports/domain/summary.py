"""A Persian rendering of one sports article, as the AI (or an admin) produced it. Untrusted
until the hallucination guard has checked it against the source text (spec A6)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from wanger_sports.domain.enums import EventType

_MARKDOWN = re.compile(r"(\*\*|__|`+|^#+\s*)", re.MULTILINE)
EVENT_TYPES = frozenset(e.value for e in EventType)

EntityType = Literal[
    "player", "team", "coach", "competition", "venue", "organization", "person", "other"
]
TransferLevel = Literal["rumor", "strong_report", "agreement", "official"]
#: spec C6 levels, weakest first
TRANSFER_LEVELS: tuple[str, ...] = ("rumor", "strong_report", "agreement", "official")
#: spec C6 transfer types (Phase 3)
TRANSFER_TYPES: tuple[str, ...] = (
    "official_transfer",
    "advanced_negotiation",
    "agreement",
    "medical",
    "contract_signed",
    "loan",
    "loan_return",
    "rumor",
    "bid",
    "rejected_bid",
    "interest",
    "release_clause",
)
#: types that claim the move is done: only allowed with the level "official"
OFFICIAL_TRANSFER_TYPES = frozenset({"official_transfer", "contract_signed", "loan_return"})
SEVERITIES: tuple[str, ...] = ("minor", "moderate", "serious", "unknown")
SUSPENSION_REASONS: tuple[str, ...] = (
    "red_card",
    "yellow_cards",
    "disciplinary",
    "doping",
    "other",
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class Entity(_Model):
    fa: str = Field(description="the name as written in the Persian text")
    original: str = Field(description="the name exactly as written in the source text")
    type: EntityType = "other"

    @field_validator("type", mode="before")
    @classmethod
    def _known_type(cls, value: object) -> object:
        allowed = EntityType.__args__  # type: ignore[attr-defined]
        return value if value in allowed else "other"


class Quote(_Model):
    fa: str = Field(description="the quotation as it appears inside «» in the Persian text")
    original: str = Field(description="the same quotation copied verbatim from the source text")
    speaker: str = Field(default="", description="who said it, as named in the source")


class Claim(_Model):
    text: str = Field(description="one factual statement of the Persian text")
    evidence: str = Field(default="", description="a verbatim excerpt of the source")


class TransferInfo(_Model):
    """Spec C6. ``fee`` and ``contract_length`` only when the source states them."""

    level: TransferLevel = "rumor"
    transfer_type: str = "rumor"
    player: str = ""
    current_club: str = ""
    potential_club: str = ""
    fee: str = ""
    contract_length: str = ""
    evidence: str = Field(default="", description="the verbatim source sentence for the level")

    @field_validator("level", mode="before")
    @classmethod
    def _known_level(cls, value: object) -> object:
        return value if value in TRANSFER_LEVELS else "rumor"

    @field_validator("transfer_type", mode="before")
    @classmethod
    def _known_type(cls, value: object) -> object:
        text = str(value or "").strip().lower()
        return text if text in TRANSFER_TYPES else "rumor"


class InjuryInfo(_Model):
    player: str = ""
    injury: str = ""
    body_part: str = ""
    severity: str = "unknown"
    expected_return: str = Field(default="", description="only if the source states it")
    evidence: str = ""

    @field_validator("severity", mode="before")
    @classmethod
    def _known_severity(cls, value: object) -> object:
        text = str(value or "").strip().lower()
        return text if text in SEVERITIES else "unknown"


class SuspensionInfo(_Model):
    """Spec C6: red card, accumulated yellow cards, disciplinary ban; length only if stated."""

    person: str = ""
    team: str = ""
    reason: str = "other"
    length: str = Field(default="", description="only if the source states it")
    evidence: str = ""

    @field_validator("reason", mode="before")
    @classmethod
    def _known_reason(cls, value: object) -> object:
        text = str(value or "").strip().lower()
        return text if text in SUSPENSION_REASONS else "other"


class ImportanceFactors(_Model):
    """0–10 each. Judgements about the event, not facts: they only order the queue. Team and
    player popularity is NOT asked of the AI (spec C6: an admin-edited table, later phase)."""

    significance: int = Field(default=0, ge=0, le=10)
    stage: int = Field(default=0, ge=0, le=10)  # how decisive the stage of the competition is
    international_scope: int = Field(default=0, ge=0, le=10)
    rarity: int = Field(default=0, ge=0, le=10)  # records, historic firsts


class SummaryDraft(_Model):
    title: str
    summary: str = Field(description="1-3 short paragraphs separated by a blank line")
    key_points: list[str] = []
    event_type: str = "other"
    sport: str | None = None
    entities: list[Entity] = []
    quotes: list[Quote] = []
    claims: list[Claim] = []
    transfer: TransferInfo | None = None
    injury: InjuryInfo | None = None
    suspension: SuspensionInfo | None = None
    importance: ImportanceFactors | None = None
    insufficient_information: bool = False

    @field_validator("event_type", mode="before")
    @classmethod
    def _known_event(cls, value: object) -> object:
        text = str(value or "").strip().lower()
        return text if text in EVENT_TYPES else EventType.OTHER.value

    def texts(self) -> list[str]:
        """Every piece of Persian text that will reach readers."""
        out = [self.title, self.summary, *self.key_points]
        if self.injury is not None and self.injury.expected_return:
            out.append(self.injury.expected_return)
        if self.transfer is not None:
            out.extend(t for t in (self.transfer.fee, self.transfer.contract_length) if t)
        if self.suspension is not None and self.suspension.length:
            out.append(self.suspension.length)
        return out

    def evidence(self) -> list[str]:
        """Verbatim excerpts the AI cites (each must be in the source)."""
        out = [c.evidence for c in self.claims if c.evidence.strip()]
        for extra in (self.transfer, self.injury, self.suspension):
            if extra is not None and extra.evidence.strip():
                out.append(extra.evidence)
        return out

    def cleaned(self) -> SummaryDraft:
        """Strip markdown the model may add (we render HTML ourselves)."""

        def clean(text: str) -> str:
            return _MARKDOWN.sub("", text).strip()

        return self.model_copy(
            update={
                "title": clean(self.title).rstrip(".۔"),
                "summary": clean(self.summary),
                "key_points": [
                    clean(k).lstrip("•-–* ").strip() for k in self.key_points if clean(k)
                ],
            }
        )
