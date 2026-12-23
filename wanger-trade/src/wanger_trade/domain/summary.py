"""A Persian rendering of one item, as the AI (or the owner) produced it. Untrusted until the
guard has checked it against the source text."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from wanger_trade.domain.enums import EventType

_MARKDOWN = re.compile(r"(\*\*|__|`+|^#+\s*)", re.MULTILINE)
EVENT_TYPES = frozenset(e.value for e in EventType)

EntityType = Literal[
    "person", "organization", "company", "asset", "indicator", "place", "term", "other"
]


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


class Cause(_Model):
    text: str = Field(description="the Persian words that state a cause")
    evidence: str = Field(default="", description="the verbatim source words that state the cause")


class EconomicFigures(_Model):
    """The headline figure of a data release; every part only if the source states it."""

    actual: str = Field(default="", description="number with its unit, e.g. ۰٫۶٪")
    forecast: str = ""
    previous: str = ""


class ImportanceFactors(_Model):
    """0-10 each. Judgements about the news, not facts: they only order the queue."""

    significance: int = Field(default=0, ge=0, le=10)
    market_impact: int = Field(default=0, ge=0, le=10)
    international_scope: int = Field(default=0, ge=0, le=10)
    surprise: int = Field(default=0, ge=0, le=10)


class SummaryDraft(_Model):
    title: str
    summary: str = Field(description="2-4 sentences")
    event_type: str = "other"
    entities: list[Entity] = []
    quotes: list[Quote] = []
    claims: list[Claim] = []
    causes: list[Cause] = []
    figures: EconomicFigures | None = None
    importance: ImportanceFactors | None = None
    insufficient_information: bool = False

    @field_validator("event_type", mode="before")
    @classmethod
    def _known_event(cls, value: object) -> object:
        text = str(value or "").strip().lower()
        return text if text in EVENT_TYPES else EventType.OTHER.value

    def texts(self) -> list[str]:
        """Every piece of prose that reaches readers (the figures are checked on their own)."""
        return [self.title, self.summary]

    def cleaned(self) -> SummaryDraft:
        """Strip markdown the model may add (we render HTML ourselves)."""

        def clean(text: str) -> str:
            return _MARKDOWN.sub("", text).strip()

        return self.model_copy(
            update={
                "title": " ".join(clean(self.title).split()).rstrip(".۔"),
                "summary": clean(self.summary),
            }
        )
