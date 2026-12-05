"""Inputs and outputs at the research execution boundary."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field


class Summary(BaseModel):
    """Legacy standalone summary output retained for callers and historical reads."""

    summary: str
    key_excerpts: str


class ClarifyWithUser(BaseModel):
    """Legacy clarification output retained for historical reads."""

    need_clarification: bool = Field(description="Whether clarification is required.")
    question: str = Field(description="Question used to clarify the report scope.")
    verification: str = Field(description="Confirmation shown before research starts.")


class ResearchQuestion(BaseModel):
    """Legacy Brief output retained for historical reads."""

    research_brief: str = Field(description="Research question used to guide research.")


class ResearchResult(BaseModel):
    """One evidence assignment with source citations in its Markdown report."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    report: str = Field(min_length=1)
    evidence_refs: list[str]
    evidence_gaps: list[str]


class ManagerResult(BaseModel):
    """Manager text with the research references collected by the Harness."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    conclusion: str = Field(min_length=1)
    research_refs: list[str]


@dataclass(frozen=True)
class ApprovedBrief:
    markdown: str
    version: str
