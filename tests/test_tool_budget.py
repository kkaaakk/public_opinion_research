"""SDK tools enforce Run-wide admission before invoking the declared callable."""

import asyncio

import pytest
from agents.tool_context import ToolContext
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.budget import BudgetExceeded, BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import generate_text
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.tools import business_tool
from open_deep_research.workflow import execution


def _executor(tool, *, coordination=False):
    harness = SDKContextHarness(role="fixture", task_id="budget")
    executor = ToolExecutor(
        "fixture",
        frozenset({"web_search", "core"}),
        {},
        {tool.name: tool},
        coordination=coordination,
    )
    harness.tool_executor = executor
    return executor, harness


def _scope(**options):
    return execution.StageContext(
        "run", "stage", "fixture", 3, Configuration(**options)
    )


async def _invoke(tool, scope, *, coordination=False, call_id="same-sdk-call"):
    executor, harness = _executor(tool, coordination=coordination)
    context = ToolContext(
        context=harness.context,
        tool_name=tool.name,
        tool_call_id=call_id,
        tool_arguments="{}",
    )
    token = execution.stage_context.set(scope)
    try:
        return await executor.invoke(tool.sdk_tool, context, "{}")
    finally:
        execution.stage_context.reset(token)


@pytest.mark.parametrize("resource", ["tool_calls", "search_calls"])
def test_tool_and_search_admission_are_hard_limits(budget_db, resource):
    calls = []

    @business_tool(domain="web_search")
    async def web_search(context: ToolContext) -> str:
        calls.append(context.tool_call_id)
        return "evidence"

    scope = _scope(budget_enabled=True, **{f"max_{resource}": 1})
    assert asyncio.run(_invoke(web_search, scope)) == "evidence"
    with pytest.raises(BudgetExceeded, match=resource):
        asyncio.run(_invoke(web_search, scope))
    assert calls == ["same-sdk-call"]
    snapshot = budget_db.usage()
    assert snapshot["tool_calls"] == snapshot["search_calls"] == 1
    receipts = budget_db.receipts("tool_calls")
    assert len(receipts) == 1 and receipts[0]["status"] == "returned"


@pytest.mark.parametrize("enabled", [False, True])
def test_disabled_or_unbounded_limits_still_record_physical_calls(budget_db, enabled):
    @business_tool(domain="web_search")
    async def web_search(context: ToolContext) -> str:
        return "evidence"

    scope = _scope(budget_enabled=enabled, max_search_calls=None if enabled else 0)
    assert asyncio.run(_invoke(web_search, scope)) == "evidence"
    assert budget_db.usage()["tool_calls"] == budget_db.usage()["search_calls"] == 1
    assert len(budget_db.receipts("tool_calls")) == 1


def test_internal_tools_keep_receipts_without_using_allowance(budget_db):
    # A trusted internal declaration remains exempt even with a search-tool name.
    @business_tool(domain="core", internal=True)
    async def web_search(context: ToolContext) -> str:
        return "memo"

    scope = _scope(budget_enabled=True, max_tool_calls=0, max_search_calls=0)
    assert asyncio.run(_invoke(web_search, scope)) == "memo"
    (receipt,) = budget_db.receipts("tool_calls")
    assert (
        receipt["internal"]
        and not receipt["search"]
        and receipt["status"] == "returned"
    )
    assert budget_db.usage()["tool_calls"] == budget_db.usage()["search_calls"] == 0


def test_storage_failure_is_control_error_and_leaves_no_phantom_receipt(
    budget_db, monkeypatch
):
    def unavailable(*_args):
        raise SQLAlchemyError("storage unavailable")

    monkeypatch.setattr(execution, "require_live_execution", unavailable)
    with pytest.raises(execution.ExecutionControlError) as caught:
        BudgetManager.admit_tool(
            _scope(), "run", "executor", "web_search", search=True, internal=False
        )
    assert isinstance(caught.value.__cause__, SQLAlchemyError)
    assert not budget_db.receipts("tool_calls")
    assert budget_db.usage()["tool_calls"] == 0


def test_manager_tool_replay_bills_only_new_physical_child_calls(
    budget_db, monkeypatch
):
    from sdk_model_support import Reply, install_sequence

    from open_deep_research.runtime import tool_executor

    requests = install_sequence(
        monkeypatch, Reply("lost result"), Reply("committed result")
    )
    saved = None

    async def checkpoint(options, invoke):
        nonlocal saved
        assert options["name"] == "por.manager_tool"
        if saved is None:
            record = await invoke()
            if len(requests) == 1:
                raise RuntimeError("uncommitted result")
            saved = record
        return saved

    monkeypatch.setattr(tool_executor.DBOS, "run_step_async", checkpoint)

    @business_tool(domain="core")
    async def specialist(context: ToolContext) -> str:
        return await generate_text("openai:fixture", "specialist task")

    scope = _scope(budget_enabled=True, max_tool_calls=0, max_model_calls=2)
    with pytest.raises(RuntimeError, match="uncommitted result"):
        asyncio.run(_invoke(specialist, scope, coordination=True))
    assert (
        asyncio.run(_invoke(specialist, scope, coordination=True)) == "committed result"
    )
    assert (
        asyncio.run(_invoke(specialist, scope, coordination=True)) == "committed result"
    )
    assert len(requests) == budget_db.usage()["model_calls"] == 2
    assert budget_db.usage()["tool_calls"] == 0
    assert not budget_db.receipts("tool_calls")
    assert saved["tool_call_id"] == "same-sdk-call" and "budget" not in saved
