"""Stored review schemas retain compatibility with older journals."""

import json

import pytest
from pydantic import ValidationError

from open_deep_research.state import ResearchReview
from open_deep_research.web.observations import stage_errors, stage_results
from open_deep_research.web.run_data import loads


def test_historical_review_deserializes_its_old_task_fields():
    task = {"task_id": "verify", "target_role": "public_signal", "objective": "Check the notice"}
    historical = {
        "__p4_model__": "ResearchReview",
        "value": {
            "research_complete": False,
            "next_tasks": [{"__p4_model__": "ResearchTask", "value": task}],
        },
    }
    assert loads(json.dumps(historical)) == {
        "research_complete": False,
        "next_tasks": [task],
    }


def test_live_review_requires_complete_schema_and_rejects_old_scheduling_fields():
    data = {
        "confirmed_findings": ["Claim verified"],
        "question_conclusions": ["The claim is verified."],
        "key_evidence": ["policy.md"],
        "risks": [],
        "recommendations": [],
        "unresolved_claims": ["Spread uncertain"],
        "conflicts": [],
        "research_gaps": [],
    }
    review = ResearchReview.model_validate(data)
    assert review.model_dump() == data
    with pytest.raises(ValidationError):
        ResearchReview.model_validate({**data, "next_tasks": []})


def test_manager_v1_history_still_uses_its_native_root_and_relay_index():
    facts = {
        ("old", "completed_stages"): [("manager_research", {}), ("generate_final_report", {})],
        ("old", "report"): "# Retained report",
        ("old", "failure"): {"step": "manager_research"},
        ("old:events", "delivery"): {"review": 2, "role_reports": {"public-evidence": 1}},
    }

    class HistoricalClient:
        def get_event(self, workflow, event, _timeout):
            return facts.get((workflow, event))

        def read_stream_offset(self, workflow, stream, offset, *, timeout_seconds):
            assert (workflow, stream, offset, timeout_seconds) == ("old:events", "events", 0, 0)
            return {"role": "public_signal", "content": "Retained evidence", "timestamp": "original"}

    client = HistoricalClient()
    result = stage_results(client, "old", "por-manager-v1")
    assert result["report"] == "# Retained report"
    assert result["completed_steps"] == [
        "manager_research", "generate_final_report", "public_signal_agent", "research_review",
    ]
    [evidence] = result["role_reports"]
    assert evidence["content"] == "Retained evidence"
    assert stage_errors(client, "old", "por-manager-v1") == [{"step": "manager_research"}]
