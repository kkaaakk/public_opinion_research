import pytest
from pydantic import ValidationError

from open_deep_research.state import ResearchResult


@pytest.mark.parametrize("update", [
    {"round": 0}, {"report": 20}, {"report": ""}, {"usage": {}},
    {"agent_role": "public_signal"}, {"evidence_refs": [123]},
])
def test_research_result_rejects_invalid_or_runtime_owned_fields(update):
    value = {"report": "Cited record", "evidence_refs": [], "evidence_gaps": [], **update}
    with pytest.raises(ValidationError):
        ResearchResult.model_validate(value)


def test_specialist_output_carries_a_source_free_research_gap():
    result = ResearchResult(report="No record was confirmed.", evidence_refs=[], evidence_gaps=["Date unknown"])
    assert result.model_dump() == {
        "report": "No record was confirmed.", "evidence_refs": [], "evidence_gaps": ["Date unknown"],
    }
