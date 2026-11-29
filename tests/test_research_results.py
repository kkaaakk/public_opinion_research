import pytest
from pydantic import ValidationError

from open_deep_research.state import ResearchArtifact, ResearchResult


@pytest.mark.parametrize("update", [
    {"round": 0}, {"report": 20}, {"report": ""}, {"usage": {}},
    {"agent_role": "public_signal"}, {"evidence_collected": True},
])
def test_research_result_rejects_invalid_or_runtime_owned_fields(update):
    value = {"report": "Cited record", "findings": [], "evidence_gaps": [], **update}
    with pytest.raises(ValidationError):
        ResearchResult.model_validate(value)


def test_program_adds_role_and_evidence_receipt_status():
    result = ResearchResult(report="Cited record", findings=["One fact"], evidence_gaps=[])
    artifact = ResearchArtifact(
        id="research-1", task="Verify timing", role="public_signal",
        evidence_collected=True, result=result,
    )
    assert artifact.result == result
    with pytest.raises(ValidationError):
        ResearchArtifact.model_validate({**artifact.model_dump(), "role": "risk_assessment"})
