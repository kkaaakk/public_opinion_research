"""Contracts for the state that remains at the research boundary."""

import open_deep_research.state as state_module
from open_deep_research.runtime.sdk_context import ObservedToolResult, SDKContextHarness
from open_deep_research.state import ManagerResult


def test_legacy_state_channels_are_removed():
    for name in (
        "DeepResearchState", "WorkflowState", "RuntimeState", "AgentInputState",
        "ResearchTask", "agents_reducer", "workflow_reducer", "runtime_reducer",
        "ReportArtifact", "ResearchArtifact", "RunState",
    ):
        assert not hasattr(state_module, name)


def test_manager_uses_successful_specialist_references_in_stable_turn_order():
    manager = SDKContextHarness(role="manager", task_id="manager")
    early, later, failed = ("RESEARCH_" + n * 20 for n in "123")
    manager.results["later"] = ObservedToolResult(
        "later", "public_signal", "{}", 2, status="succeeded", result_ref=later,
    )
    manager.results["failed"] = ObservedToolResult(
        "failed", "public_signal", "{}", 1, status="failed", result_ref=failed,
    )
    manager.results["early"] = ObservedToolResult(
        "early", "internal_knowledge", "{}", 1, status="succeeded", result_ref=early,
    )
    manager.results["page"] = ObservedToolResult(
        "page", "get_research_result", "{}", 3, status="succeeded", result_ref=early, internal=True,
    )
    result = ManagerResult(conclusion="Some facts remain unresolved.", research_refs=manager.research_refs())
    assert result.research_refs == [early, later]
    assert set(result.model_dump()) == {"conclusion", "research_refs"}
