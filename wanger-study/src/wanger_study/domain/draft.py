"""The Persian text of one item, as the AI (or the owner) wrote it. Untrusted until the guard has
checked every statement against the source's own sentences.

There is no free text: each statement carries the source's words it comes from. Deadlines, country,
level, status, source and link are not here at all: the bot writes those itself.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

MAX_SUMMARY = 3
MAX_CONDITIONS = 3
_MARKS = re.compile(r"\*\*|__|`+|^#+\s*|[«»“”\"]", re.MULTILINE)
FUNDING_LABEL = "پوشش مالی:"
CONDITION_LABEL = "شرط:"


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class Statement(_Model):
    text: str = Field(description="one Persian sentence")
    evidence: list[str] = Field(
        default=[], description="the source sentence(s) it comes from, copied word for word"
    )


class Name(_Model):
    fa: str = Field(description="the name as written in the Persian text")
    original: str = Field(description="the name exactly as written in the source text")


class Draft(_Model):
    title: Statement
    summary: list[Statement] = Field(description="1 to 3 sentences")
    funding: Statement | None = Field(
        default=None, description="what the source says is paid; null when it does not say"
    )
    conditions: list[Statement] = Field(
        default=[], description="the main conditions, at most 3; empty when the source has none"
    )
    names: list[Name] = []
    insufficient_information: bool = False
    #: these two can only send an item to the owner, never release one
    visa_or_immigration: bool = False
    doubtful: bool = Field(
        default=False,
        description="an agency's advertisement, a promise, or money asked in advance",
    )

    def statements(self) -> list[Statement]:
        """Everything readers will see, in a fixed order (the verifier's indexes)."""
        funding = [self.funding] if self.funding else []
        return [self.title, *self.summary, *funding, *self.conditions]

    @property
    def summary_text(self) -> str:
        return " ".join(s.text for s in self.summary)

    def cleaned(self) -> Draft:
        """Without markdown or quotation marks (we render HTML ourselves); empty parts dropped."""

        def clean(item: Statement) -> Statement:
            text = " ".join(_MARKS.sub("", item.text).split())
            return Statement(text=text, evidence=[e for e in item.evidence if e.strip()])

        title = clean(self.title)
        funding = clean(self.funding) if self.funding else None
        return self.model_copy(
            update={
                "title": title.model_copy(update={"text": title.text.rstrip(".۔")}),
                "summary": [c for c in map(clean, self.summary) if c.text],
                "funding": funding if funding and funding.text else None,
                "conditions": [c for c in map(clean, self.conditions) if c.text],
            }
        )

    # ------------------------------------------------------------------ the owner's edit
    def as_lines(self) -> str:
        """The editable form; ``from_lines`` reads it back."""
        lines = [self.title.text, *(s.text for s in self.summary)]
        if self.funding:
            lines.append(f"{FUNDING_LABEL} {self.funding.text}")
        lines += [f"{CONDITION_LABEL} {c.text}" for c in self.conditions]
        return "\n".join(lines)

    @classmethod
    def from_lines(cls, text: str) -> Draft | None:
        """First line: the headline. Labelled lines: funding, conditions. The rest: the summary."""
        lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
        summary: list[Statement] = []
        conditions: list[Statement] = []
        funding: Statement | None = None
        for line in lines[1:]:
            if line.startswith(FUNDING_LABEL):
                funding = Statement(text=line.removeprefix(FUNDING_LABEL).strip())
            elif line.startswith(CONDITION_LABEL):
                conditions.append(Statement(text=line.removeprefix(CONDITION_LABEL).strip()))
            else:
                summary.append(Statement(text=line))
        if not lines or not summary:
            return None
        draft = cls(
            title=Statement(text=lines[0]),
            summary=summary,
            funding=funding,
            conditions=conditions,
        ).cleaned()
        return draft if draft.title.text and draft.summary else None
