"""Reports use the same model allowance and preserve the configured context bound."""

import pytest
from test_role_reports_propagation import ARTIFACT, BRIEF, REF, RESEARCH

from open_deep_research.budget import BudgetExceeded, BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.workflow.execution import StageContext
from open_deep_research.workflow.reporting import report_input


def test_report_model_uses_the_same_run_allowance_as_research(budget_db):
    cfg = Configuration(budget_enabled=True, max_model_calls=2)
    research = StageContext("run", "research", "research", 0, cfg)
    report = StageContext("run", "report", "generate_final_report", 0, cfg)
    BudgetManager.admit_model(research, "run", "executor")
    BudgetManager.admit_model(report, "run", "executor")
    with pytest.raises(BudgetExceeded, match="model_calls"):
        BudgetManager.admit_model(research, "run", "executor")
    assert budget_db.usage()["model_calls"] == 2


@pytest.mark.parametrize("limit", ["max_input_tokens", "max_output_tokens"])
def test_report_assignment_uses_the_context_window_and_fixed_output_config(limit):
    cfg = Configuration(budget_enabled=True, final_report_model_max_tokens=3000, **{limit: 1})
    expected = report_input(BRIEF, RESEARCH, {REF: ARTIFACT}, {}, cfg.model_copy(update={"budget_enabled": False}), "2000–4000")
    assert report_input(BRIEF, RESEARCH, {REF: ARTIFACT}, {}, cfg, "2000–4000") == expected
    assert expected[1] == 3000
