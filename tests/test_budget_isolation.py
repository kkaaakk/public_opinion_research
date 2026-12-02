"""Independent model and business-tool limits share a single Run balance."""

import pytest

from open_deep_research.budget import BudgetExceeded, BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.workflow.execution import StageContext


def test_exhausted_tool_quota_does_not_reject_a_model_request(budget_db):
    scope = StageContext("run", "stage", "role", 0, Configuration(
        budget_enabled=True, max_tool_calls=0, max_model_calls=1
    ))
    with pytest.raises(BudgetExceeded, match="tool_calls"):
        BudgetManager.admit_tool(scope, "run", "executor", "lookup", search=False, internal=False)
    BudgetManager.admit_model(scope, "run", "executor")
    assert budget_db.usage()["model_calls"] == 1
    assert budget_db.usage()["tool_calls"] == 0


def test_exhausted_model_quota_does_not_reject_a_tool_request(budget_db):
    scope = StageContext("run", "stage", "role", 0, Configuration(
        budget_enabled=True, max_tool_calls=1, max_model_calls=0
    ))
    with pytest.raises(BudgetExceeded, match="model_calls"):
        BudgetManager.admit_model(scope, "run", "executor")
    BudgetManager.admit_tool(scope, "run", "executor", "lookup", search=False, internal=False)
    assert budget_db.usage()["model_calls"] == 0
    assert budget_db.usage()["tool_calls"] == 1
