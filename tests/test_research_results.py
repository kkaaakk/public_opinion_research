"""Schema of a committed Manager producer result."""
import pytest

from open_deep_research.state import ResearchRoleResult


@pytest.mark.parametrize("update", [
    {"role": "risk_assessment"}, {"round": 0}, {"report": 20},
    {"evidence_collected": "true"}, {"transcript": []}, {"budget_delta": {}},
])
def test_result_schema_rejects_invalid_or_retired_fields(update):
    with pytest.raises(ValueError):
        ResearchRoleResult.model_validate(
            {"role": "public_signal", "round": 1, "report": "Public sources", **update}
        )
