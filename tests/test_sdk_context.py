"""Exercise the SDK context harness without any Research Graph dependency."""

import asyncio
import threading

import pytest
from agents import Agent, function_tool
from agents.exceptions import MaxTurnsExceeded, UserError
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from budget_support import budget_scope
from test_sdk_runtime import TOKENS, _runtime, _tool

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import metered_model_response
from open_deep_research.runtime import tool_executor
from open_deep_research.runtime.sdk_context import (
    CONTEXT_HOOKS,
    NOT_INVOKED,
    BatchSettlement,
    ObservedToolResult,
    SDKContextHarness,
)
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.tools import business_tool, register_tool
from open_deep_research.tools.manager import ToolManager
from open_deep_research.web.run_data import digest
from open_deep_research.workflow.execution import ExecutionControlError


def _executor(tool, name="search", domain="web_search"):
    return ToolExecutor(
        "public_signal",
        frozenset({domain}),
        {},
        {name: tool},
    )


def _harness(**kwargs):
    return SDKContextHarness(
        role="public_signal", task_id="task-1", **kwargs
    )


def _declared(name="search"):
    async def body(query: str = ""):
        return f"evidence {query}"

    return register_tool(
        function_tool(
            body, name_override=name, strict_mode=True, failure_error_function=None
        ),
        domain="web_search",
    )


def _tool_context(harness, call_id, name="search", arguments='{"query":"q"}'):
    return ToolContext(
        context=harness.context,
        tool_name=name,
        tool_call_id=call_id,
        tool_arguments=arguments,
    )


def test_history_units_partition_at_observed_response_boundaries():
    harness = _harness()
    items = [
        {"role": "user", "content": "task"},
        {"type": "function_call", "call_id": "a", "name": "search", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a", "output": "first"},
        {"role": "assistant", "content": "analysis"},
        {"type": "function_call", "call_id": "b", "name": "search", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "b", "output": "second"},
        {"role": "assistant", "content": "done"},
    ]
    starts = [items[1], items[3], items[6]]
    harness._response_starts = [digest(item) for item in starts]
    head, units = harness.history_units(items)
    assert head == [items[0]]
    assert [turn for turn, _ in units] == [0, 1, 2]
    assert units[0][1] == items[1:3]
    assert units[1][1] == items[3:6]
    assert units[2][1] == items[6:]


def test_history_units_preserve_unknown_history_for_capacity_error():
    harness = _harness()
    items = [{"role": "user", "content": "task"}]
    head, units = harness.history_units(items)
    assert head == items
    assert units == []

    first = {"role": "assistant", "content": "first"}
    second = {"role": "assistant", "content": "second"}
    harness._response_starts = [digest(first), digest(second)]
    for ambiguous in ([second, first], [first, second, first], [second]):
        assert harness.history_units(ambiguous) == (ambiguous, [])


def test_can_compact_unit_requires_complete_call_output_pairs():
    complete = [
        {"type": "reasoning", "summary": []},
        {"type": "function_call", "call_id": "a", "name": "search", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a", "output": "result"},
    ]
    assert SDKContextHarness.can_compact_unit(complete)
    assert not SDKContextHarness.can_compact_unit(complete[:-1])
    assert not SDKContextHarness.can_compact_unit(
        [*complete, {"role": "user", "content": "new task"}]
    )
    assert not SDKContextHarness.can_compact_unit(
        [
            {
                "type": "function_call",
                "call_id": "a",
                "name": "search",
                "arguments": "{}",
            },
            {
                "type": "function_call_output",
                "call_id": "b",
                "output": "result",
            },
        ]
    )


@pytest.mark.parametrize(
    "arguments", ['{"query":3}', '{"limit":100}', "[]", "{"]
)
def test_tool_validation_is_recorded_as_failure(arguments):
    harness = _harness()

    async def search(query: str, limit: int = 3):
        return "unexpected"

    tool = register_tool(
        function_tool(
            search, name_override="search", strict_mode=True, failure_error_function=None
        ),
        domain="web_search",
    )
    executor = _executor(tool)
    harness.tool_executor = executor

    def ask(_call):
        return [function_call("search", arguments, call_id="invalid")]

    model = ScriptedModel(
        [ModelStep.respond(ask), [assistant_message("validation handled")]]
    )
    agent = Agent(
        name="fixture",
        instructions="fixture",
        model=model,
        tools=ToolManager.bind([tool]),
    )
    asyncio.run(harness.run(agent, [{"role": "user", "content": "task"}]))
    assert harness.results["invalid"].status == "failed"
    assert harness.last_settlement.succeeded


def test_tool_records_are_restored_and_conflicts_rejected():
    harness = _harness()
    record = ObservedToolResult(
        tool_call_id="call-1",
        tool_name="search",
        arguments_json='{"query":"q"}',
        model_turn=1,
        status="succeeded",
        model_output="result",
    )
    harness.results["call-1"] = record
    harness.restore_tool(
        {
            "tool_call_id": "call-1",
            "tool_name": "search",
            "arguments_json": '{"query":"q"}',
            "model_turn": 1,
            "status": "succeeded",
            "model_output": "restored result",
            "error_type": None,
        }
    )
    assert harness.results["call-1"].model_output == "restored result"
    assert harness.results["call-1"].status == "succeeded"
    with pytest.raises(ExecutionControlError, match="does not match"):
        harness.restore_tool(
            {
                "tool_call_id": "call-1",
                "tool_name": "other",
                "arguments_json": '{"query":"q"}',
                "model_turn": 1,
            }
        )


def test_settlement_reports_live_and_pending_calls():
    harness = _harness()
    harness.results["done"] = ObservedToolResult(
        tool_call_id="done",
        tool_name="search",
        arguments_json="{}",
        model_turn=0,
        status="succeeded",
    )
    harness.results["running"] = ObservedToolResult(
        tool_call_id="running",
        tool_name="search",
        arguments_json="{}",
        model_turn=0,
        status="running",
    )
    # The executor entered this call, so it may still be running a body that
    # settlement has no right to declare finished.
    settlement = asyncio.run(harness.settle("test"))
    assert settlement == BatchSettlement(
        reason="test", in_flight_call_ids=("running",)
    )
    assert not settlement.succeeded


def test_settlement_closes_a_call_the_executor_never_entered():
    """A hook-only observation has no invocation behind it and must not stay live."""
    tool = _declared()
    harness = _harness()
    harness.tool_executor = _executor(tool)
    context = _tool_context(harness, "ghost")

    asyncio.run(CONTEXT_HOOKS.on_tool_start(context, None, tool.sdk_tool))
    assert harness.results["ghost"].status == "pending"

    settlement = asyncio.run(harness.settle("cancelled"))
    assert settlement.succeeded
    record = harness.results["ghost"]
    assert (record.status, record.model_output, record.error_type) == (
        "cancelled",
        None,
        NOT_INVOKED,
    )


def test_observation_announced_during_settlement_is_born_terminal():
    """A late SDK hook must not reintroduce a live record after settlement."""
    tool = _declared()
    harness = _harness()
    harness.tool_executor = _executor(tool)
    asyncio.run(harness.settle("exception"))

    asyncio.run(CONTEXT_HOOKS.on_tool_start(_tool_context(harness, "late"), None, tool.sdk_tool))

    assert harness.results["late"].status == "cancelled"
    assert harness.results["late"].error_type == NOT_INVOKED
    assert asyncio.run(harness.settle("exception")).succeeded


@pytest.mark.parametrize("coordination", [False, True])
def test_duplicate_sdk_callback_shares_execution_and_validates_arguments(monkeypatch, coordination):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        body_calls, step_calls = [], []

        @business_tool(domain="web_search")
        async def search(context: ToolContext, query: str) -> str:
            body_calls.append(query)
            entered.set()
            await release.wait()
            return "evidence"

        async def step(options, execute):
            step_calls.append(options["name"])
            return await execute()

        monkeypatch.setattr(tool_executor.DBOS, "run_step_async", step)
        harness = _harness()
        executor = ToolExecutor(
            "public_signal", frozenset({"web_search"}), {}, {"search": search},
            coordination=coordination,
        )
        harness.tool_executor = executor
        bound, = ToolManager.bind([search])
        first = _tool_context(harness, "same")
        same_args = _tool_context(harness, "same", arguments='{ "query": "q" }')
        changed_args = _tool_context(harness, "same", arguments='{"query":"other"}')
        async with harness.invocation():
            initial = asyncio.create_task(bound.on_invoke_tool(first, first.tool_arguments))
            await asyncio.wait_for(entered.wait(), timeout=2)
            duplicate = asyncio.create_task(bound.on_invoke_tool(same_args, same_args.tool_arguments))
            try:
                with pytest.raises(ValueError, match="different invocation"):
                    await bound.on_invoke_tool(changed_args, changed_args.tool_arguments)
            finally:
                release.set()
            assert await asyncio.gather(initial, duplicate) == ["evidence", "evidence"]
        assert body_calls == ["q"]
        assert step_calls == (["por.manager_tool"] * 2 if coordination else [])
        assert harness.results["same"].model_output == "evidence"
        assert harness.last_settlement.succeeded

    asyncio.run(scenario())


def test_sync_tool_survives_cancel_and_drain_timeout_without_reopening_admission(budget_db):
    async def scenario():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        async def unexpected_request(_durable):
            pytest.fail("A draining tool must not start a model request")

        @business_tool(domain="web_search")
        def search(context: ToolContext, query: str) -> str:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(metered_model_response("openai:fixture", unexpected_request))
            return f"evidence {query}"

        harness = _harness(settlement_timeout=0.01)
        harness.tool_executor = _executor(search)
        bound, = ToolManager.bind([search])
        current = _tool_context(harness, "running")
        late = _tool_context(harness, "late")
        with budget_scope(Configuration()) as scope:
            try:
                with pytest.raises(ExecutionControlError, match="Unsettled SDK tool results"):
                    async with harness.invocation():
                        owner = asyncio.create_task(bound.on_invoke_tool(current, current.tool_arguments))
                        await asyncio.wait_for(entered.wait(), timeout=2)
                        owner.cancel()
                assert not owner.done() and scope.unsettled
                assert harness.last_settlement == BatchSettlement(
                    "completed", ("running",), "ToolDrainTimeout"
                )
                assert harness.results["running"].status == "running"
                with pytest.raises(asyncio.CancelledError):
                    await bound.on_invoke_tool(late, late.tool_arguments)
                assert harness.results["late"].error_type == NOT_INVOKED
                assert budget_db.usage()["tool_calls"] == 1
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=2)
            assert harness.results["running"].status == "succeeded"
            assert scope.unsettled and await harness.tool_executor.drain(0.1) == ()
            assert [row["status"] for row in budget_db.receipts("tool_calls")] == ["returned"]
            assert budget_db.usage()["model_calls"] == 0

    asyncio.run(scenario())


def test_exit_observation_cannot_replace_the_agent_failure(monkeypatch):
    harness = _harness()
    original = BudgetExceeded("original failure")

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("observation unavailable")

    monkeypatch.setattr(harness, "_observe", unavailable)

    async def scenario():
        async with harness.invocation():
            raise original

    with pytest.raises(BudgetExceeded) as error:
        asyncio.run(scenario())
    assert error.value is original
    assert harness.last_settlement.succeeded


@pytest.mark.parametrize("attempt", range(20))
def test_parallel_failing_tool_settles_every_record_terminal(attempt, budget_db):
    """Repeat the sibling race: no record may stay live, no allowance is refunded."""
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def search(query: str, limit: int = 3):
        if query == "blocked":
            started.set()
            await blocked.wait()
            return "never returned"
        # Bounded so a serial SDK loop fails loudly instead of hanging.
        await asyncio.wait_for(started.wait(), timeout=10)
        raise BudgetExceeded("Tool summary ran out of allowance")

    tool = _tool(coroutine=search)
    model = ScriptedModel(
        [
            [
                function_call(tool.name, {"query": "blocked"}, call_id="call-blocked"),
                function_call(tool.name, {"query": "failing"}, call_id="call-failing"),
            ]
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime(tools=[tool], model=model, budget_db=budget_db)

    with pytest.raises(UserError) as caught:
        asyncio.run(runtime.run("collect evidence"))
    assert isinstance(caught.value.__cause__, BudgetExceeded)

    harness = runtime.harness
    assert harness.last_settlement is not None
    assert harness.last_settlement.succeeded
    assert {
        call_id: record.status for call_id, record in harness.results.items()
    } == {"call-blocked": "cancelled", "call-failing": "failed"}
    assert harness.results["call-blocked"].error_type == "CancelledError"
    # Both calls were admitted before either body ran, so neither is refunded.
    assert runtime.budget_usage["tool_calls"] == 2


def test_runner_rejects_handoffs_and_tool_guardrails():
    harness = _harness()
    agent = Agent(name="fixture", instructions="fixture", model=ScriptedModel([]))
    agent.handoffs.append(
        Agent(name="other", instructions="other", model=ScriptedModel([]))
    )
    with pytest.raises(ValueError, match="without handoffs"):
        asyncio.run(harness.run(agent, "task"))

    harness = _harness()
    tool = function_tool(lambda: "ok", name_override="guarded")
    tool.tool_output_guardrails = [object()]
    agent = Agent(
        name="fixture",
        instructions="fixture",
        model=ScriptedModel([]),
        tools=[tool],
    )
    with pytest.raises(ValueError, match="guardrails"):
        asyncio.run(harness.run(agent, "task"))


def test_max_turns_is_raised_by_the_sdk_loop():
    harness = _harness()

    async def loop() -> str:
        return "again"

    tool = register_tool(
        function_tool(
            loop, name_override="loop", strict_mode=True, failure_error_function=None
        ),
        domain="web_search",
    )
    executor = _executor(tool, name="loop")
    harness.tool_executor = executor
    agent = Agent(
        name="fixture",
        instructions="fixture",
        model=ScriptedModel(
            [
                [function_call("loop", "{}", call_id=f"call-{index}")]
                for index in range(3)
            ]
        ),
        tools=ToolManager.bind([tool]),
    )
    with pytest.raises(MaxTurnsExceeded):
        asyncio.run(harness.run(agent, "task", max_turns=2))
    assert harness.last_settlement is not None
