"""Contracts for the Manager's business-only state."""

from dataclasses import fields

import open_deep_research.state as state_module
from open_deep_research.state import (
    ApprovedBrief,
    ResearchArtifact,
    ResearchResult,
    RunState,
)


def artifact(identity, *, role="public_signal", report="Cited evidence"):
    return ResearchArtifact(
        id=identity,
        role=role,
        task="Confirm the timeline",
        evidence_collected=True,
        result=ResearchResult(report=report, findings=["Timeline verified"], evidence_gaps=[]),
    )


def test_run_state_contains_only_business_artifacts():
    assert {field.name for field in fields(RunState)} == {
        "brief", "research_results",
    }


def test_legacy_state_channels_are_removed():
    for name in (
        "DeepResearchState", "WorkflowState", "RuntimeState", "AgentInputState",
        "ResearchTask", "agents_reducer", "workflow_reducer", "runtime_reducer",
        "ReportArtifact", "ManagerResult",
    ):
        assert not hasattr(state_module, name)


def test_an_evidence_version_is_order_independent_and_bound_to_the_brief():
    brief = ApprovedBrief("Approved content", "brief-2")
    early = artifact("public-v1")
    later = artifact("public-v2", report="A distinct follow-up with citations")
    knowledge = artifact("internal-v1", role="internal_knowledge")
    results = {"early-call": early, "knowledge-call": knowledge, "later-call": later}
    state = RunState(brief, results)
    replay = RunState(brief, dict(reversed(tuple(results.items()))))
    assert state == replay
    assert state.research_version == replay.research_version
    assert state.research_version != RunState(brief, {"early-call": early}).research_version
    assert state.research_version != RunState(ApprovedBrief(brief.markdown, "brief-1"), results).research_version
    assert state.research_results["early-call"].result.report == "Cited evidence"
    assert state.research_results["later-call"].result.report == later.result.report
    assert not RunState(brief).research_results
