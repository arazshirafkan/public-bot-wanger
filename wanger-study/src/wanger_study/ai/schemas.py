"""What each AI operation must answer (validated with Pydantic; anything else is a failure)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from wanger_study.domain.draft import Draft


class DraftedItem(Draft):
    id: str


class DraftsOutput(BaseModel):
    """``summarize`` and ``rewrite``."""

    model_config = ConfigDict(extra="ignore")
    items: list[DraftedItem]


class StatementVerdict(BaseModel):
    index: int = Field(ge=0)
    supported: bool
    reason: str = ""


class VerifiedItem(BaseModel):
    id: str
    statements: list[StatementVerdict]


class VerifyOutput(BaseModel):
    """``verify``: a second look at every statement."""

    model_config = ConfigDict(extra="ignore")
    items: list[VerifiedItem]
