"""Reports share the Run budget and use their own configured output limit."""

import asyncio

import pytest
from sdk_model_support import Reply, install_sequence
from test_role_reports_propagation import ARTIFACT, BRIEF, REF, RESEARCH, VALID_REPORT

from open_deep_research.budget import BudgetExceeded, BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.workflow import reporting
from open_deep_research.workflow.execution import StageContext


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
def test_report_assignment_and_output_cap_are_independent_of_run_budget(limit, monkeypatch):
    cfg = Configuration(budget_enabled=True, final_report_model_max_tokens=3000, **{limit: 1})
    expected, _, _ = reporting.report_input(
        BRIEF, RESEARCH, {REF: ARTIFACT}, {}, cfg.model_copy(update={"budget_enabled": False}),
    )

    async def load(*_args):
        return {REF: ARTIFACT}, {}

    monkeypatch.setattr(reporting, "_load_research", load)
    requests = install_sequence(monkeypatch, Reply(VALID_REPORT))
    asyncio.run(reporting.generate_report("run", BRIEF, RESEARCH, {"configurable": cfg.model_dump()}))
    request, = requests
    assert request.prompt == expected
    assert request.max_tokens == 3000
