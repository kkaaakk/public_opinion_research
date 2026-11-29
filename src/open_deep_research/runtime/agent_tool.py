"""Keep each native Agent Tool invocation's resources local to that call."""

from collections.abc import Callable
from dataclasses import replace

from agents import Agent, RunConfig
from agents.tool_context import ToolContext
from dbos import DBOS
from langchain_core.runnables import RunnableConfig

from open_deep_research.budget import budget_capture
from open_deep_research.configuration import Configuration
from open_deep_research.mcp.domain_filter import get_tool_domain
from open_deep_research.observability.telemetry import telemetry_enabled
from open_deep_research.runtime.sdk_context import (
    CONTEXT_HOOKS,
    AgentContext,
    SDKContextHarness,
)
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.state import ResearchRoleResult, ResearchTask
from open_deep_research.tools import BusinessTool, register_tool
from open_deep_research.workflow.execution import stage_timeout


async def _final_text(result) -> str:
    text = result.final_output
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Specialist did not produce a report")
    return text.strip()


def specialist_tool(
    agent: Agent[AgentContext],
    *,
    role: str,
    description: str,
    domains: frozenset[str],
    declarations: list[BusinessTool],
    config: Configuration,
    runtime_config: RunnableConfig,
    assignment: Callable[[str], tuple[int, str, list[ResearchTask]]],
) -> BusinessTool:
    """Install one POR callback around the SDK's Agent Tool."""
    catalog = {tool.name: tool for tool in declarations}
    native = agent.as_tool(
        role,
        description,
        custom_output_extractor=_final_text,
        failure_error_function=None,
        max_turns=config.max_react_tool_calls if catalog else 1,
        run_config=RunConfig(
            call_model_input_filter=SDKContextHarness.filter_model_input,
            tracing_disabled=not telemetry_enabled(),
            trace_include_sensitive_data=False,
        ),
        hooks=CONTEXT_HOOKS,
    )

    async def invoke(context: ToolContext[AgentContext], arguments: str):
        parent = context.context
        budget = parent.tool_executor.budget
        round_, instruction, tasks = assignment(role)
        harness = SDKContextHarness(
            role=role,
            task_id=context.tool_call_id,
            research_round=round_,
            config=config,
            runtime_config=runtime_config,
            settlement_timeout=parent.harness.settlement_timeout,
        )
        executor = ToolExecutor(
            role,
            domains,
            config,
            runtime_config,
            budget,
            catalog,
            agent_step=DBOS.step_id,
        )
        harness.tool_executor = executor
        context.context = replace(
            parent, harness=harness, tool_executor=executor, assignment=instruction
        )
        with budget_capture() as usage:
            try:
                async with (
                    stage_timeout(config.workflow_step_timeout_seconds),
                    harness.invocation(),
                ):
                    await executor.confirm_operations(allow_lookup=True)
                    report = await native.on_invoke_tool(context, arguments)
                await executor.confirm_operations()
            finally:
                context.context = parent
                budget.add(usage)

        if not catalog:
            return {"report": report}
        evidence = any(
            item.status == "succeeded"
            and get_tool_domain(catalog[item.tool_name]) != "core"
            for item in harness.results.values()
            if item.tool_name in catalog
        )
        if not evidence:
            report += "\n\nNo evidence-producing tool returned successfully for this assignment."
        result = ResearchRoleResult(
            role=role,
            round=round_,
            report=report,
            evidence_collected=evidence,
        )
        return {
            "research_result": result.model_dump(mode="json"),
            "tasks": [task.model_dump(mode="json") for task in tasks],
        }

    return register_tool(
        replace(native, on_invoke_tool=invoke), domain="core", effect="read"
    )
