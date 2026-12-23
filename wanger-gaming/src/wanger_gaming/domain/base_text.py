"""The structured English base text of one item: what every language is made from. Pure.

The AI proposes it (untrusted), ``domain/guard.py`` checks it against the source. An empty or
missing field is normal: nothing is filled in from outside the source.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from wanger_gaming.domain.enums import EventType

_SPACES = re.compile(r"[ \t]+")
#: kinds of names that keep their official spelling in every language
KEPT_KINDS = frozenset({"game", "series", "studio", "publisher", "platform", "product"})


class Certainty(StrEnum):
    """The status line of a post. Set by rules, the same in every language."""

    OFFICIAL = "official"
    REPORT = "report"
    RUMOR = "rumor"


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class NameRef(_Model):
    name: str = Field(max_length=200)
    kind: Literal[
        "game", "series", "studio", "publisher", "platform", "product", "person", "other"
    ] = "other"


class Claim(_Model):
    text: str
    evidence: str = ""


class Quote(_Model):
    text: str
    original: str = ""
    speaker: str = ""


class ReleaseDate(_Model):
    """Only as precise as the source: missing parts stay empty."""

    year: int | None = Field(default=None, ge=1970, le=2100)
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)
    quarter: int | None = Field(default=None, ge=1, le=4)
    evidence: str = ""


class Figure(_Model):
    """One number several outlets may state differently. Never shown unless they do."""

    kind: Literal["layoffs", "sales", "deal_value"]
    value: str = ""
    evidence: str = ""


class ImportanceFactors(_Model):
    significance: int = Field(default=5, ge=0, le=10)
    audience: int = Field(default=5, ge=0, le=10)
    rarity: int = Field(default=0, ge=0, le=10)


class BaseDraft(_Model):
    title: str
    summary: str
    event_type: str = EventType.OTHER.value
    rumor: bool = False
    accusation: bool = False
    platforms: list[str] = []
    release: ReleaseDate | None = None
    figures: list[Figure] = []
    names: list[NameRef] = []
    quotes: list[Quote] = []
    claims: list[Claim] = []
    importance: ImportanceFactors = ImportanceFactors()
    insufficient_information: bool = False

    def cleaned(self) -> BaseDraft:
        def tidy(text: str) -> str:
            lines = (_SPACES.sub(" ", line).strip() for line in text.splitlines())
            return "\n".join(line for line in lines if line)

        return self.model_copy(
            update={"title": " ".join(self.title.split()), "summary": tidy(self.summary)}
        )

    @property
    def event(self) -> EventType:
        try:
            return EventType(self.event_type)
        except ValueError:
            return EventType.OTHER

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.summary}"

    @property
    def game(self) -> str | None:
        return next((n.name for n in self.names if n.kind == "game"), None)


def certainty_of(*, official_source: bool, rumor: bool) -> Certainty:
    """Never raised: a rumour stays one even from an official source, and a press article about an
    official announcement stays a report."""
    if rumor:
        return Certainty.RUMOR
    return Certainty.OFFICIAL if official_source else Certainty.REPORT
