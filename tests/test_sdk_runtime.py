"""Exercise both research agents through the real offline SDK Runner."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Annotated

import pytest
from agents import Agent, FunctionTool, function_tool
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.usage import Usage
from pydantic import Field

from open_deep_research.budget import (
    ModelBudgetExceeded,
    budget_capture,
    capture_budget_usage,
    model_budget_admission,
)
from open_deep_research.configuration import Configuration
from open_deep_research.public_opinion_agents import (
    PUBLIC_OPINION_AGENT_ORDER,
    get_public_opinion_agent_spec,
)
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.sdk_runtime import MeteredModel, RunBudget
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.tools import BusinessTool
from open_deep_research.tools.manager import ToolManager

ROLES = PUBLIC_OPINION_AGENT_ORDER
TOKENS = Usage(
    requests=1,
    input_tokens=10,
    output_tokens=4,
    total_tokens=14,
    input_tokens_details={"cached_tokens": 2, "cache_write_tokens": 1},
    output_tokens_details={"reasoning_tokens": 3},
)


def _tool(
    role="public_signal",
    *,
    coroutine=None,
    func=None,
    with_context=None,
    name=None,
    domain=None,
    effect=None,
) -> BusinessTool:
    tool_name = name or (
        "web_search" if role == "public_signal" else "rag_search"
    )
    tool_domain = domain or (
        "web_search" if role == "public_signal" else "rag"
    )

    async def default_search(query: str, limit: int = 3):
        return f"Evidence {query}, limit={limit} [source: fixture]"

    async def run_business(context, query: str, limit: int):
        if with_context is not None:
            return await with_context(context, query=query, limit=limit)
        if coroutine is not None:
            return await coroutine(query=query, limit=limit)
        if func is not None:
            return await asyncio.to_thread(func, query=query, limit=limit)
        return await default_search(query=query, limit=limit)

    @function_tool(
        name_override=tool_name,
        description_override="Search cited evidence",
        use_docstring_info=False,
        strict_mode=False,
        failure_error_function=None,
    )
    async def declared(
        context: ToolContext,
        query: str,
        limit: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> str:
        return await context.context.tool_executor.execute(
            context, run_business, context, query, limit
        )

    return BusinessTool(
        declared,
        domain=tool_domain,
        effect=effect or "protected",
    )


class _SDKFixture:
    """Run the same SDK/Harness/Executor used by a specialist, with fixture tools."""

    def __init__(
        self, role="public_signal", *, model=None, tools=None, config=None,
        initial_budget=None, research_round=1, task_id=None,
    ):
        self.role = role
        self.config = config or Configuration(research_model="openai:fixture")
        cfg = {"configurable": {"fixture": "operator-config"}}
        self.spec = get_public_opinion_agent_spec(role)
        self.tools = tools if tools is not None else [_tool(role)]
        self.model = model or ScriptedModel([[assistant_message("finished")]])
        self.system_prompt = self.spec.format_system_prompt(
            retrieval_tool_prompt="fixture tools",
            mcp_prompt="",
            date="2026-10-17",
            organization_context="fixture organization",
        )
        self.harness = SDKContextHarness(
            role=role, task_id=task_id or role, research_round=research_round,
            config=self.config, runtime_config=cfg,
        )
        self.budget = RunBudget(initial_budget or {})
        self.harness.tool_executor = ToolExecutor(
            role, self.spec.allowed_domains, self.config, cfg, self.budget,
            {tool.name: tool for tool in self.tools},
        )
        self.agent = Agent(
            name=role, model=MeteredModel(self.model),
            tools=ToolManager.bind(self.tools), instructions=self.system_prompt,
        )

    @property
    def budget_usage(self):
        return self.budget.projected()

    async def run(self, task):
        with budget_capture() as usage:
            self.budget.delta = usage
            with model_budget_admission(self.config, self.budget.projected):
                result = await self.harness.run(
                    self.agent, task, max_turns=self.config.max_react_tool_calls
                )
        capture_budget_usage(usage)
        return SimpleNamespace(report=result.final_output, budget=usage)


_runtime = _SDKFixture


@pytest.mark.parametrize("role", ROLES)
def test_research_agents_execute_sdk_model_tool_model_with_contracts(role):
    invoked = []

    async def search(query: str, limit: int = 3):
        invoked.append((query, limit))
        return "CITED_EVIDENCE"

    tool = _tool(role, coroutine=search)

    def final(call):
        assert all(isinstance(item, dict) for item in call.input)
        outputs = [
            item for item in call.input if item.get("type") == "function_call_output"
        ]
        assert [(item["call_id"], item["output"]) for item in outputs] == [
            ("lookup", "CITED_EVIDENCE")
        ]
        assert call.system_instructions == runtime.system_prompt
        assert runtime.spec.expected_output in call.system_instructions
        return [assistant_message(f"{role} final report")]

    model = ScriptedModel(
        [
            [function_call(tool.name, '{"query":"brand"}', call_id="lookup")],
            ModelStep.respond(final),
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime(role, model=model, tools=[tool])
    with budget_capture() as captured:
        result = asyncio.run(runtime.run("initial assignment"))
    model.assert_complete()
    assert len(model.calls) == 2
    assert invoked == [("brand", 3)]
    assert all(isinstance(item, FunctionTool) for item in runtime.agent.tools)
    assert runtime.agent.tools[0].params_json_schema == tool.sdk_tool.params_json_schema
    assert result.report == f"{role} final report"
    assert result.budget["model_calls"] == 2
    assert result.budget["tool_calls"] == result.budget["search_calls"] == 1
    assert result.budget["input_tokens"] == 20
    assert result.budget["total_tokens"] == 28
    assert result.budget["input_token_details"] == {
        "cache_read": 4,
        "cache_creation": 2,
    }
    assert result.budget["output_token_details"] == {"reasoning": 6}
    assert captured == result.budget
    assert runtime.harness.results["lookup"].status == "succeeded"


# 验证 Agent 在多轮工具调用后由普通最终回复自然结束，且仍执行报告整理。
def test_agent_ends_naturally_after_multiple_tool_rounds():
    queries = []

    async def search(query: str, limit: int = 3):
        queries.append(query)
        return f"evidence for {query}"

    tool = _tool(coroutine=search, effect="read")
    model = ScriptedModel(
        [
            [function_call(tool.name, '{"query":"first"}', call_id="call-1")],
            [function_call(tool.name, '{"query":"second"}', call_id="call-2")],
            [assistant_message("final evidence summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime(tools=[tool], model=model)
    result = asyncio.run(runtime.run("collect evidence"))
    model.assert_complete()

    assert queries == ["first", "second"]
    assert runtime.harness.results["call-1"].status == "succeeded"
    assert runtime.harness.results["call-2"].status == "succeeded"
    assert result.budget["tool_calls"] == 2
    assert runtime.agent.tool_use_behavior == "run_llm_again"
    assert {bound.name for bound in runtime.tools} == {tool.name}
    assert result.report == "final evidence summary"


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "arguments", ['{"query":3}', '{"limit":100}', '{"query":"q","limit":0}', "[]", "{"]
)
def test_tool_schema_validation_prevents_invalid_execution(role, arguments):
    invoked = []

    async def search(**kwargs):
        invoked.append(kwargs)
        return "unexpected"

    tool = _tool(role, coroutine=search)
    model = ScriptedModel(
        [
            [function_call(tool.name, arguments, call_id="invalid")],
            [assistant_message("validation handled")],
        ]
    )
    runtime = _runtime(role, model=model, tools=[tool])
    result = asyncio.run(runtime.run("task"))
    assert not invoked
    assert runtime.harness.results["invalid"].status == "failed"
    assert "validation handled" in result.report
    assert result.budget["model_calls"] == 2


@pytest.mark.parametrize("role", ROLES)
def test_execution_boundary_denies_tools_outside_the_role(role):
    # Assembly filters by domain; the executor re-reads the policy before every
    # call so a tool cannot run after its authorization is gone.
    forbidden = _tool(name="untrusted", domain="unclassified")
    model = ScriptedModel(
        [
            [function_call("untrusted", '{"query":"q"}', call_id="denied")],
            [assistant_message("permission denied")],
        ]
    )
    runtime = _runtime(role, model=model, tools=[forbidden])
    asyncio.run(runtime.run("task"))

    assert runtime.harness.results["denied"].status == "failed"
    assert "no longer authorized" in str(runtime.harness.results["denied"].observation)
    assert runtime.budget_usage.get("tool_calls", 0) == 0

    tool = _tool(role)

    def revoke(call):
        executor = runtime.harness.tool_executor
        executor.tools[tool.name] = replace(tool, domain="unclassified")
        return [function_call(tool.name, '{"query":"q"}', call_id="revoked")]

    model = ScriptedModel(
        [ModelStep.respond(revoke), [assistant_message("permission denied")]]
    )
    runtime = _runtime(role, model=model, tools=[tool])
    asyncio.run(runtime.run("task"))
    assert runtime.harness.results["revoked"].status == "failed"
    assert runtime.budget_usage.get("tool_calls", 0) == 0


@pytest.mark.parametrize("role", ROLES)
def test_sync_async_tools_execute_once_in_sdk_parallel_batch(role):
    calls = []

    def sync_search(query: str, limit: int = 3):
        calls.append(("sync", query))
        capture_budget_usage(
            {"model_calls": 1, "input_tokens": 7, "output_tokens": 2, "total_tokens": 9}
        )
        return "sync evidence"

    async def async_search(query: str, limit: int = 3):
        calls.append(("async", query))
        return "async evidence"

    tools = [
        _tool(role, func=sync_search),
        _tool(role, coroutine=async_search, name="second_search"),
    ]
    model = ScriptedModel(
        [
            [
                function_call(tools[0].name, '{"query":"s"}', call_id="s"),
                function_call(tools[1].name, '{"query":"a"}', call_id="a"),
            ],
            [assistant_message("both executed")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime(role, model=model, tools=tools)
    result = asyncio.run(runtime.run("task"))
    assert sorted(calls) == [("async", "a"), ("sync", "s")]
    assert result.budget["model_calls"] == 3
    assert result.budget["input_tokens"] == 27
    assert result.budget["total_tokens"] == 37


@pytest.mark.parametrize("kind", ["raises", "business_error", "rag_error"])
def test_explicit_tool_failure_status_is_retained(kind):
    async def fail(query: str, limit: int = 3):
        if kind == "raises":
            raise RuntimeError("MCP transport or business failure")
        if kind == "business_error":
            return '{"success":false,"error":"denied"}'
        return "Local RAG search failed: offline fixture"

    tool = _tool("internal_knowledge", coroutine=fail)
    runtime = _runtime(
        "internal_knowledge",
        tools=[tool],
        model=ScriptedModel(
            [
                [function_call(tool.name, '{"query":"q"}', call_id="failed")],
                [assistant_message("failure acknowledged")],
            ]
        ),
    )
    result = asyncio.run(runtime.run("task"))
    assert runtime.harness.results["failed"].status == "failed"
    assert result.budget["tool_calls"] == 1
    assert "failure acknowledged" in result.report


@pytest.mark.parametrize(
    ("limits", "initial_calls", "expected_calls"),
    [
        ({"max_model_calls": 5}, 5, 0),
        ({"max_model_calls": 2}, 0, 1),
        ({"max_input_tokens": TOKENS.input_tokens}, 0, 1),
    ],
    ids=["before-first-request", "final-report-reserve", "token-ceiling"],
)
def test_exhausted_model_budget_stops_without_fabricating_a_report(
    limits, initial_calls, expected_calls
):
    tool = _tool("public_signal")
    runtime = _runtime(
        "public_signal",
        tools=[tool],
        model=ScriptedModel(
            [
                [function_call(tool.name, '{"query":"q"}', call_id="one")],
                [assistant_message("should not be requested")],
            ],
            default_usage=TOKENS,
        ),
        initial_budget={"model_calls": initial_calls},
        config=Configuration(
            research_model="openai:fixture",
            budget_enabled=True,
            **limits,
        ),
    )
    with pytest.raises(ModelBudgetExceeded):
        asyncio.run(runtime.run("task"))
    assert len(runtime.model.calls) == runtime.budget.delta.get("model_calls", 0) == expected_calls
    assert runtime.harness.last_settlement.succeeded
    if expected_calls:
        assert runtime.harness.results["one"].status == "succeeded"
