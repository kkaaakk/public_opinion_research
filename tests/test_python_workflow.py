"""Verify deterministic scheduling, State ownership and failure accounting offline."""

import asyncio

import pytest
from langchain_core.messages import HumanMessage

from open_deep_research.budget import (
    ModelBudgetExceeded,
    budget_capture,
    capture_budget_usage,
)
from open_deep_research.configuration import Configuration
from open_deep_research.workflow import get_workflow, intake
from open_deep_research.workflow.execution import failure_kind

ROLES = ("public_signal", "internal_knowledge")


def config(**updates):
    return {
        "configurable": {
            "business_agent_runtime": "openai_agents",
            "workflow_backend": "python",
            "rag_query_image_enabled": False,
            "allow_clarification": False,
            "enabled_business_agents": list(ROLES),
            **updates,
        }
    }


def initial():
    return {
        "messages": [HumanMessage(content="brand recall", id="input")],
        "runtime": {
            "budget": {
                "model_calls": 7,
                "input_tokens": 70,
                "output_tokens": 7,
                "total_tokens": 77,
            }
        },
    }


def test_backend_selection_rejects_retired_in_process_factory():
    for cfg in ({}, config()):
        with pytest.raises(ValueError, match="durable Run API"):
            get_workflow(cfg)
    assert "business_agent_runtime" not in Configuration.model_fields
    assert "workflow_backend" not in Configuration.model_fields
    with pytest.raises(ValueError):
        Configuration(workflow_backend="unknown")
    with pytest.raises(ValueError):
        Configuration(workflow_step_timeout_seconds=0)


@pytest.mark.parametrize(
    "error,kind",
    [
        (ModelBudgetExceeded(), "budget_exhausted"),
        (TimeoutError(), "timeout"),
        (asyncio.CancelledError(), "cancelled"),
    ],
)
def test_failure_kinds(error, kind):
    assert failure_kind(error) == kind


def test_failed_planner_preserves_its_nested_capture(monkeypatch):
    async def run():
        calls = []

        async def invoke(model_name, prompt, *args, **kwargs):
            calls.append("planner")
            capture_budget_usage({"model_calls": 1, "input_tokens": 9})
            raise RuntimeError("planner failed")

        monkeypatch.setattr(intake, "generate_structured", invoke)
        with budget_capture() as usage, pytest.raises(RuntimeError, match="planner failed"):
            await intake.plan_research(initial()["messages"], config(), {})
        assert calls == ["planner"]
        assert usage["model_calls"] == 1 and usage["input_tokens"] == 9

    asyncio.run(run())
