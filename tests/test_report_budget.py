"""Delivery-aware call and token allowances keep the last audit available."""

import pytest

from open_deep_research.budget import (
    MANAGER_REPORT_RESERVE,
    REPORT_AUDIT_RESERVE,
    RESEARCH_RESERVE,
    DeliveryReserveReached,
    ModelBudgetExceeded,
    require_physical_model_budget,
)
from open_deep_research.configuration import Configuration


def test_delivery_can_use_reserved_calls_in_order_and_never_exceed_the_ledger():
    cfg = Configuration(budget_enabled=True, max_model_calls=7)
    with pytest.raises(DeliveryReserveReached):
        require_physical_model_budget(cfg, {}, {"model_calls": 3}, reserve_report=RESEARCH_RESERVE)
    require_physical_model_budget(cfg, {}, {"model_calls": 3}, reserve_report=MANAGER_REPORT_RESERVE)
    require_physical_model_budget(cfg, {}, {"model_calls": 4}, reserve_report=REPORT_AUDIT_RESERVE)
    require_physical_model_budget(cfg, {}, {"model_calls": 5}, reserve_report=REPORT_AUDIT_RESERVE - 1)
    require_physical_model_budget(cfg, {}, {"model_calls": 6}, reserve_report=0)
    with pytest.raises(ModelBudgetExceeded):
        require_physical_model_budget(cfg, {}, {"model_calls": 7}, reserve_report=0)


@pytest.mark.parametrize("limit", ["max_input_tokens", "max_output_tokens"])
def test_research_cannot_spend_the_token_reserve(limit):
    cap = 400 if limit == "max_input_tokens" else 180
    cfg = Configuration(
        budget_enabled=True, context_capacity_tokens=100,
        research_model_max_tokens=40, final_report_model_max_tokens=60,
        **{limit: cap + 20},
    )
    actual = {limit.removeprefix("max_"): 20}
    with pytest.raises(DeliveryReserveReached):
        require_physical_model_budget(cfg, {}, actual, reserve_report=RESEARCH_RESERVE)
    require_physical_model_budget(cfg, {}, actual, reserve_report=MANAGER_REPORT_RESERVE)
