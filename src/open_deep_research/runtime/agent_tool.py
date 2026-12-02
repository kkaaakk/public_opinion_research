"""Keep each native Agent Tool invocation's resources local to that call."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from uuid import uuid4

from agents import Agent, RunConfig, RunResult
from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError
from agents.tool_context import ToolContext
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ValidationError

from open_deep_research.configuration import Configuration
from open_deep_research.ids import stable_id
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.observability.telemetry import telemetry_enabled
from open_deep_research.runtime.agent_memory import save_memory
from open_deep_research.runtime.sdk_context import (
    CONTEXT_HOOKS,
    AgentContext,
    SDKContextHarness,
    SpecialistSettlement,
)
from open_deep_research.runtime.tool_executor import ToolExecutor, _ToolRejected
from open_deep_research.state import (
    ReportArtifact,
    ResearchArtifact,
    ResearchResult,
    ReviewedResearch,
)
from open_deep_research.tools import BusinessTool, register_tool
from open_deep_research.workflow.execution import (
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
    enabled: bool = True,
) -> BusinessTool:
    """Wrap native structured input and full output in the existing Tool Step."""
    catalog = {tool.name: tool for tool in declarations}
    is_report = role == "report_agent"

    def native_tool(assignment_text="", *, extract=None):
        return agent.as_tool(
            role,
            description,
            parameters=parameters,
            input_builder=lambda _: assignment_text,
            custom_output_extractor=extract,
            is_enabled=enabled,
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
        if not enabled:
            raise _ToolRejected(f"{role} is disabled for this Run.")
        try:
            params = parameters.model_validate_json(arguments)
        except ValidationError:
            raise _ToolRejected(f"Invalid structured arguments for {role}.") from None

        parent = context.context
        instruction, review, output_limit = assignment(params)
        executor = ToolExecutor(role, domains, runtime_config, catalog)
        harness = SDKContextHarness(
            role=role,
            task_id=context.tool_call_id,
            config=config,
            runtime_config=runtime_config,
            settlement_timeout=parent.harness.settlement_timeout,
            attempt_id=uuid4().hex,
        )
        harness.tool_executor = executor
        harness.accepted_artifacts = parent.harness.accepted_artifacts.copy()
        scope = stage_context.get()
        child_scope = (
            scope.for_tool(role if is_report else role + "_agent", context.tool_call_id)
            if scope
            else None
        )
        if child_scope is not None:
            child_scope.max_model_output_tokens = output_limit
            child_scope.owner_task = asyncio.current_task()
        token = stage_context.set(child_scope)
        settlement = None

        async def extract(result: RunResult) -> str:
            nonlocal settlement
            settlement = _artifact_receipt(
                role, parent.harness.task_id, context.tool_call_id, review, params,
                result.final_output, harness,
            )
            return settlement.model_output

        try:
            context.context = harness.context
            async with stage_timeout(config.workflow_step_timeout_seconds):
                async with harness.invocation():
                    native = native_tool(instruction, extract=extract)
                    await native.on_invoke_tool(context, arguments)
                if settlement is None:
                    raise _ToolRejected(f"{role} did not complete.")
                if harness.run_id is not None:
                    artifact = settlement.artifact
                    await save_memory(harness.run_id, role, artifact["id"], artifact)
            return settlement
        except (ModelOutputError, ModelBehaviorError, MaxTurnsExceeded) as exc:
            if persisted_control_error(exc) is not None or (
                child_scope is not None and child_scope.unsettled
            ):
                raise
            raise _ToolRejected(
                f"{role} did not produce a valid result ({type(exc).__name__})."
            ) from None
        finally:
            if child_scope is not None and child_scope.unsettled:
                scope.unsettled = True
            stage_context.reset(token)
            context.context = parent

    return register_tool(
        replace(native_tool(), on_invoke_tool=invoke), domain="core"
    )


def _artifact_receipt(role, task_id, call_id, review, params, output, harness) -> SpecialistSettlement:
    from open_deep_research.tools import tool_result_text
    from open_deep_research.tools.memory import RESULT_PAGE_CHARS

    if role == "report_agent":
        from open_deep_research.workflow.reporting import validate_report

        if not isinstance(output, str) or not output.strip():
            raise ModelOutputError("Specialist did not produce a final report")
        output = output.strip()
        try:
            validate_report(output)
        except ModelOutputError as exc:
            raise _ToolRejected(str(exc)) from None
        assert isinstance(review, ReviewedResearch)
        report = ReportArtifact(
            id=stable_id("REPORT", task_id, call_id, review.model_dump_json(), output),
            markdown=output,
            review=review,
        )
        receipt = tool_result_text({
            "result_id": report.id,
            "research_version": review.research_version,
            "summary": next((line.lstrip("# ").strip()[:300] for line in output.splitlines() if line.strip()), ""),
            "total_chars": len(output),
            "page_chars": RESULT_PAGE_CHARS,
        })
        return SpecialistSettlement(report.model_dump(mode="json"), receipt)

    if not isinstance(output, ResearchResult) or not output.report.strip():
        raise ModelOutputError("Specialist did not produce a final research result")
    evidence_calls = [
        item for item in harness.results.values() if item.status == "succeeded" and item.evidence
    ]
    tool_refs = sorted(item.result_ref for item in evidence_calls if item.result_ref is not None)
    artifact = ResearchArtifact(
        id=stable_id("RESEARCH", task_id, call_id, output.model_dump_json(), bool(evidence_calls), tool_refs),
        role=role,
        task=params.task.strip(),
        result=output,
        evidence_collected=bool(evidence_calls),
        tool_refs=tool_refs,
    )
    receipt = tool_result_text({
        "result_id": artifact.id,
        "summary": [finding[:360] for finding in output.findings[:6]],
        "evidence_collected": artifact.evidence_collected,
        "evidence_tool_calls": len(evidence_calls),
        "coverage_gaps": [gap[:300] for gap in output.evidence_gaps[:6]],
    })
    return SpecialistSettlement(artifact.model_dump(mode="json"), receipt)
