"""A follow-up takes the current assignment and the locked Brief."""

from open_deep_research.runtime.business_agent import research_assignment
from open_deep_research.state import ApprovedBrief


def test_manager_can_send_a_focused_followup_with_an_earlier_reference():
    ref = "RESEARCH_" + "3" * 20
    assignment = research_assignment(
        ApprovedBrief("Brief with original scope", "lock-v2"),
        {"task": f"Verify timing in the notice using {ref}."},
    )
    assert "Brief with original scope" in assignment
    assert f"Verify timing in the notice using {ref}." in assignment
