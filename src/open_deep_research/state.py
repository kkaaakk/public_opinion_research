"""Business artifacts accepted by one Manager invocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from open_deep_research.ids import stable_id

ResearchRole = Literal["public_signal", "internal_knowledge"]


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
    findings: list[str]
    evidence_gaps: list[str]


class ResearchArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: str
    role: ResearchRole
    task: str
    result: ResearchResult
    evidence_collected: bool
    tool_refs: list[str] = Field(default_factory=list)


class ResearchReview(BaseModel):
    """The Manager's native final output for the approved Brief."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    confirmed_findings: list[str]
    question_conclusions: list[str] = Field(
        min_length=1,
        description="Brief question and conclusion, including any question that cannot be determined.",
    )
    key_evidence: list[str] = Field(
        description="Key findings with exact source locators and accepted TOOL_ references where useful.",
    )
    unresolved_claims: list[str]
    conflicts: list[str]
    risks: list[str]
    recommendations: list[str]
    research_gaps: list[str]


class ReviewedResearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    research_version: str
    conclusion: ResearchReview


@dataclass(frozen=True)
class ApprovedBrief:
    markdown: str
    version: str


@dataclass
class RunState:
    brief: ApprovedBrief
    research_results: dict[str, ResearchArtifact] = field(default_factory=dict)

    @property
    def research_version(self) -> str:
        return stable_id(
            "EVIDENCE",
            self.brief.version,
            *(result.id for _, result in sorted(self.research_results.items())),
            length=32,
        )
