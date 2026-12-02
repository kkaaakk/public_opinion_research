"""An evidence assignment can use prior results from the same specialist."""

from test_state_architecture import artifact

from open_deep_research.runtime.business_agent import research_assignment
from open_deep_research.state import ApprovedBrief, RunState


def test_manager_can_send_a_focused_followup_with_only_the_relevant_prior_results():
    state = RunState(
        ApprovedBrief("Brief with original scope", "lock-v2"),
        {
            "public": artifact("public-1", report="Public claim [https://example.test]"),
            "knowledge": artifact("internal-1", role="internal_knowledge", report="Private playbook"),
        },
    )
    assignment = research_assignment(state, "public_signal", "Verify timing in the notice.")
    assert "Brief with original scope" in assignment and "lock-v2" in assignment
    assert "Verify timing in the notice." in assignment
    assert "public-1" in assignment and "get_research_result" in assignment
    assert all(text not in assignment for text in ("Public claim", "internal-1", "Private playbook"))
