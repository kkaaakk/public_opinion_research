"""Reducers and focused producer assignments shared by the Manager."""
from test_python_workflow import gap as _task

from open_deep_research.runtime.business_agent import research_assignment
from open_deep_research.state import agents_reducer


def test_role_report_reducer_preserves_initial_and_followup_reports() -> None:
    """A follow-up report is appended instead of replacing the initial report."""
    merged = agents_reducer(
        {"public_signal": {"report": "round one evidence"}},
        {"public_signal": {"report": "round two evidence"}},
    )

    assert "round one evidence" in merged["public_signal"]["report"]
    assert "round two evidence" in merged["public_signal"]["report"]


# 验证补充任务说明聚焦缺口，不重新要求全面调查。
def test_followup_assignment_contains_only_gap_tasks() -> None:
    """Follow-up assignments explain the gap and avoid a generic repeat survey."""
    task = _task("regulator-notice", "public_signal")
    assignment = research_assignment(
        {
            "workflow": {"brief": "brand risk", "round": 2, "pending_tasks": [task]},
            "agents": {"public_signal": {"report": "round one"}},
        },
        "public_signal",
    )

    assert "regulator-notice" in assignment
    assert task.objective in assignment
    assert "Do not repeat the first-round comprehensive survey" in assignment
