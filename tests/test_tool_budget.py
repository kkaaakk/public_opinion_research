"""Run-level tool admission replaces Producer-local budget races."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError
from test_sdk_runtime import _tool

from open_deep_research.configuration import Configuration
from open_deep_research.runtime import tool_executor
from open_deep_research.runtime.sdk_context import ObservedToolResult
from open_deep_research.runtime.sdk_runtime import RunBudget
from open_deep_research.runtime.tool_executor import ToolExecutor, _ToolRejected
from open_deep_research.workflow.execution import ExecutionControlError, stage_context


def _executor(config, *, initial=None):
    tool = _tool("public_signal")
    return ToolExecutor(
        "public_signal",
        frozenset({"core", "web_search"}),
        config,
        {"configurable": {}},
        RunBudget(initial=initial or {}),
        {tool.name: tool},
    )


def _record(call_id="call-1"):
    return ObservedToolResult(
        sdk_run_id="SDK_run_public_signal",
        tool_call_id=call_id,
        tool_name="web_search",
        arguments_json='{"query":"q"}',
        args={"query": "q"},
        model_turn=0,
    )


def _in_scope(executor, call_id="call-1"):
    token = stage_context.set(SimpleNamespace(run_id="run-1", generation=3))
    try:
        asyncio.run(executor._admit(_record(call_id)))
    finally:
        stage_context.reset(token)


def test_run_admission_accepts_and_charges_one_call(monkeypatch):
    calls = []

    def allow(*args, generation):
        assert generation == 3
        calls.append(args)
        return "admitted"

    monkeypatch.setattr(tool_executor, "admit_tool_call", allow)
    executor = _executor(
        Configuration(
            research_model="openai:fixture",
            budget_enabled=True,
            max_tool_calls=1,
            max_search_calls=1,
        )
    )
    _in_scope(executor)

    assert calls[0][1] == "run-1"
    assert calls[0][-1] is True
    assert executor.budget.delta["tool_calls"] == 1
    assert executor.budget.delta["search_calls"] == 1


def test_run_admission_rejection_returns_an_ordinary_tool_error(monkeypatch):
    def deny(*args, generation):
        return "rejected"

    monkeypatch.setattr(tool_executor, "admit_tool_call", deny)
    executor = _executor(
        Configuration(research_model="openai:fixture", budget_enabled=True, max_tool_calls=1)
    )

    with pytest.raises(_ToolRejected, match="Budget guard skipped"):
        _in_scope(executor)

    assert executor.budget.delta["tool_calls"] == 0
    assert executor.budget.delta["degradation_reasons"]


def test_admission_storage_failure_is_a_control_error(monkeypatch):
    def fail(*args, generation):
        raise SQLAlchemyError("admission storage unavailable")

    monkeypatch.setattr(tool_executor, "admit_tool_call", fail)
    executor = _executor(
        Configuration(research_model="openai:fixture", budget_enabled=True, max_tool_calls=1)
    )

    with pytest.raises(ExecutionControlError) as caught:
        _in_scope(executor)

    assert isinstance(caught.value.__cause__, SQLAlchemyError)
    assert executor.budget.delta.get("tool_calls", 0) == 0


def test_unbounded_tool_limits_still_record_the_call(monkeypatch):
    calls = []

    def allow(*args, generation):
        assert generation == 3
        calls.append(args)
        return "admitted"

    monkeypatch.setattr(tool_executor, "admit_tool_call", allow)
    executor = _executor(
        Configuration(
            research_model="openai:fixture",
            budget_enabled=True,
            max_model_calls=10,
        )
    )
    _in_scope(executor)

    # Enforcement is off, but the call is still recorded as an admitted fact.
    assert calls[0][5] == "web_search" and calls[0][-1] is True
    assert executor.budget.delta["tool_calls"] == 1


def test_disabled_budget_still_records_the_call(monkeypatch):
    calls = []

    def allow(*args, generation):
        assert generation == 3
        calls.append(args)
        return "admitted"

    monkeypatch.setattr(tool_executor, "admit_tool_call", allow)
    executor = _executor(
        Configuration(research_model="openai:fixture", budget_enabled=False)
    )
    _in_scope(executor)

    assert len(calls) == 1
    assert executor.budget.delta["tool_calls"] == 1
