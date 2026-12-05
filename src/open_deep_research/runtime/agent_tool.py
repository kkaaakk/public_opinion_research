"""Keep each native Agent Tool invocation's resources local to that call."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from uuid import uuid4

from agents import Agent, RunConfig
from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError
from agents.tool_context import ToolContext
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel

from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.observability.telemetry import telemetry_enabled
from open_deep_research.runtime.sdk_context import (
    CONTEXT_HOOKS,
    AgentContext,
    SDKContextHarness,
)
from open_deep_research.runtime.tool_executor import ToolExecutor, _ToolRejected
from open_deep_research.state import ResearchResult
from open_deep_research.tools import BusinessTool, register_tool
from open_deep_research.workflow.execution import (
    check_cancellation,
    persisted_control_error,
    stage_context,
    stage_timeout,
)


def specialist_tool(
    agent: Agent[AgentContext],
    *,
    role: str,
    description: str,
    domains: frozenset[str],
    declarations: list[BusinessTool],
    config: Configuration,
    runtime_config: RunnableConfig,
    parameters: type[BaseModel],
    assignment: Callable,
) -> BusinessTool:
    """Bind a fresh child context around the native Agent Tool."""
    catalog = {tool.name: tool for tool in declarations}
    native = agent.as_tool(
        role,
        description,
        parameters=parameters,
        input_builder=lambda options: assignment(options["params"]),
        failure_error_function=None,
        max_turns=config.specialist_max_turns,
        run_config=RunConfig(
            call_model_input_filter=SDKContextHarness.filter_model_input,
            tracing_disabled=not telemetry_enabled(),
            trace_include_sensitive_data=False,
        ),
        hooks=CONTEXT_HOOKS,
    )

    async def invoke(context: ToolContext[AgentContext], arguments: str):
        parent = context.context
        call = parent.harness.results.get(context.tool_call_id)
        harness = SDKContextHarness(
            role=role,
            task_id=context.tool_call_id,
            config=config,
            runtime_config=runtime_config,
            attempt_id=uuid4().hex,
        )
        harness.tool_executor = ToolExecutor(role, domains, runtime_config, catalog)
        harness.inherit_memory(parent.harness)
        scope = stage_context.get()
        child_scope = (
            scope.for_tool(role + "_agent", context.tool_call_id)
            if scope
            else None
        )
        if child_scope is not None:
            child_scope.owner_task = asyncio.current_task()
        token = stage_context.set(child_scope)
        try:
            context.context = harness.context
            async with stage_timeout(config.workflow_step_timeout_seconds):
                async with harness.invocation():
                    output = await native.on_invoke_tool(context, arguments)
                if child_scope is not None:
                    await check_cancellation(child_scope.run_id)
            if not isinstance(output, ResearchResult) or not output.report.strip():
                raise ModelOutputError("Specialist did not produce a final research result")
            if call is not None:
                visible = harness.visible_memory()
                call.evidence_sources = {
                    ref: visible[ref] for ref in output.evidence_refs if ref in visible
                }
            return output
        except (ModelOutputError, ModelBehaviorError, MaxTurnsExceeded) as exc:
            if persisted_control_error(exc) is not None:
                raise
            raise _ToolRejected(
                f"{role} did not produce a valid result ({type(exc).__name__})."
            ) from None
        finally:
            stage_context.reset(token)
            context.context = parent

    return register_tool(replace(native, on_invoke_tool=invoke), domain="core")
