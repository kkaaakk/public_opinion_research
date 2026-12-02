from copy import deepcopy

import pytest
from test_state_architecture import artifact

from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import estimate_text_tokens
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.state import (
    ApprovedBrief,
    ReportArtifact,
    ResearchReview,
    ReviewedResearch,
    RunState,
)
from open_deep_research.workflow.reporting import report_input

BRIEF = "# Approved brief\n\n## Requirements\nPreserve all scoped questions and constraints."
REPORT = "# Draft\nSummary.\n\n## Sources\nCitations and a risk assessment."


def make_state():
    return RunState(
        ApprovedBrief(BRIEF, "approved-2"),
        {
            "pub": artifact("public-a", report="Cited notice https://example.test"),
            "know": artifact("internal-a", role="internal_knowledge", report="Handbook [SOURCE: evidence.md]"),
            "more": artifact("public-b", report="Follow-up public timeline"),
        },
    )


def make_review(state):
    return ReviewedResearch(
        research_version=state.research_version,
        conclusion=ResearchReview(
            research_complete=True, confirmed_findings=["A fact from the notice"],
            unresolved_claims=["Unverified customer claim"], conflicts=["Conflicting dates"],
            research_gaps=["No validated audience count"],
        ),
    )


def test_report_receives_all_accepted_evidence_and_review_from_state():
    state = make_state()
    review = make_review(state)
    original = deepcopy(state)
    config = Configuration(organization_context="Manufacturer and service centers")
    prompt, output_limit = report_input(state, review, None, config)
    assert state == original
    assert output_limit == config.final_report_model_max_tokens
    for text in (
        BRIEF, "Manufacturer and service centers", "https://example.test",
        "[SOURCE: evidence.md]", "Follow-up public timeline", "Unverified customer claim",
        "Conflicting dates", "No validated audience count", "risk assessment", "response strategy",
    ):
        assert text in prompt


def test_revision_includes_previous_candidate_and_complete_feedback():
    state = make_state()
    review = make_review(state)
    state.review = review
    state.report = ReportArtifact(id="draft-1", markdown=REPORT, review=review)
    prompt, _ = report_input(state, review, "Add the escalation owner.", Configuration())
    assert REPORT in prompt and "draft-1" in prompt and "Add the escalation owner." in prompt


def test_report_bounds_evidence_without_losing_brief_review_or_revision():
    state = make_state()
    state.research_results["pub"] = artifact("big-source", report="source excerpt " * 10000)
    review = make_review(state)
    cfg = Configuration(context_capacity_tokens=8000, final_report_model_max_tokens=2000)
    prompt, cap = report_input(state, review, None, cfg)
    assert BRIEF in prompt and "Unverified customer claim" in prompt
    assert "Evidence excerpt bounded" in prompt and "[SOURCE: evidence.md]" in prompt
    assert estimate_text_tokens(prompt) + cap < cfg.context_capacity_tokens
    with pytest.raises(ModelOutputError, match='context window'):
        report_input(state, review, None, Configuration(context_capacity_tokens=512))
