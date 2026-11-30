"""Keep each native Agent Tool invocation's resources local to that call."""

from collections.abc import Callable
from dataclasses import replace

from agents import Agent, RunConfig
from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError
from agents.tool_context import ToolContext
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ValidationError

from open_deep_research.budget import (
    REPORT_AUDIT_RESERVE,
    RESEARCH_RESERVE,
    DeliveryReserveReached,
    ModelBudgetExceeded,
    budget_capture,
)
from open_deep_research.configuration import Configuration
from open_deep_research.ids import stable_id
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.mcp.domain_filter import get_tool_domain
from open_deep_research.observability.telemetry import telemetry_enabled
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


def _has_evidence(name, domain, observation) -> bool:
    # Starting or polling a social Actor establishes a receipt, not evidence.
    if domain == "core" or (domain == "social_media" and name != "get-dataset-items"):
        return False
    if not isinstance(observation, str):
        return bool(observation)
    text = observation.strip()
    return text not in {"", "[]", "{}", "null"} and not text.startswith(
        (
            "No valid search results",
            "No relevant local knowledge",
            "No local RAG",
            "Local RAG retrieval is disabled",
        )
    )


async def _final_output(result) -> str:
    """Extract only a completed Agent's native final output."""
    output = result.final_output
    if isinstance(output, ResearchResult) and output.report.strip():
        return output.model_dump_json()
    if isinstance(output, str) and output.strip():
        return output.strip()
    raise ModelOutputError("Specialist did not produce a final result")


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
    def native_tool(*, session=None, assignment_text=None, extract=_final_output):
        return agent.as_tool(
            role,
            description,
            parameters=parameters,
            input_builder=lambda _: assignment_text or "Complete the assignment supplied for this call.",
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
            session=session,
        )

    async def invoke(context: ToolContext[AgentContext], arguments: str):
        if not enabled:
            raise _ToolRejected(f"{role} is disabled for this Run.")
        try:
            params = parameters.model_validate_json(arguments)
        except ValidationError:
            raise _ToolRejected(f"Invalid structured arguments for {role}.") from None

        parent = context.context
        if ((config.memory.session_enabled or config.memory.working_memory_enabled)
                and parent.harness.first_tool_calls.get(role, context.tool_call_id) != context.tool_call_id):
            raise _ToolRejected(f"Combine same-turn assignments into one call to {role}.")
        budget = parent.tool_executor.budget
        prompt_error = None
        try:
            instruction, review, output_limit = assignment(params, budget.projected())
        except ModelBudgetExceeded as exc:
            prompt_error = str(exc)
        if prompt_error is not None:
            raise _ToolRejected(prompt_error)

        executor = ToolExecutor(role, domains, config, runtime_config, budget, catalog)
        harness = SDKContextHarness(
            role=role,
            task_id=context.tool_call_id,
            config=config,
            runtime_config=runtime_config,
            settlement_timeout=parent.harness.settlement_timeout,
            attempt_id=executor.attempt_id,
        )
        harness.tool_executor = executor
        context.context = replace(parent, harness=harness, assignment=instruction)
        scope = stage_context.get()
        child_scope = (
            scope.for_tool(role if is_report else role + "_agent", context.tool_call_id)
            if scope
            else None
        )
        if child_scope is not None:
            child_scope.reserve_report = (
                REPORT_AUDIT_RESERVE if is_report else RESEARCH_RESERVE
            )
            child_scope.max_model_output_tokens = output_limit
        token = stage_context.set(child_scope)
        output = rejection = artifact = None

        async def extract(result):
            nonlocal artifact
            complete = await _final_output(result)
            artifact, receipt = _artifact_receipt(
                role, parent.harness.task_id, context.tool_call_id, review, params,
                complete, harness, catalog,
            )
            return receipt
        with budget_capture() as usage:
            try:
                async with (
                    stage_timeout(config.workflow_step_timeout_seconds),
                    harness.invocation(),
                ):
                    await executor.confirm_operations(allow_lookup=True)
                    await harness.load_session(parent.harness)
                    native = native_tool(
                        session=harness.session,
                        assignment_text=instruction if harness.session is not None else None,
                        extract=extract,
                    )
                    output = await native.on_invoke_tool(context, arguments)
                await executor.confirm_operations()
            except Exception as exc:
                control = persisted_control_error(exc)
                if child_scope is not None and child_scope.unsettled:
                    raise
                if isinstance(exc, _ToolRejected):
                    rejection = str(exc)
                elif isinstance(control, DeliveryReserveReached):
                    rejection = str(control)
                elif control is None and isinstance(
                    exc, (ModelOutputError, ModelBehaviorError, MaxTurnsExceeded)
                ):
                    rejection = (
                        f"{role} did not produce a valid result ({type(exc).__name__})."
                    )
                else:
                    if child_scope is not None:
                        (control or exc).model_reserve = child_scope.reserve_report
                    raise
                await executor.confirm_operations()
            finally:
                if child_scope is not None and child_scope.unsettled:
                    scope.unsettled = True
                stage_context.reset(token)
                context.context = parent
                budget.add(usage)

        if rejection is not None:
            raise _ToolRejected(rejection)
        if artifact is None or not isinstance(output, str):
            raise _ToolRejected(f"{role} did not complete.")
        harness.sync_progress()
        return SpecialistSettlement(
            artifact, output, await harness.save_session(),
            harness.progress if config.memory.working_memory_enabled else None,
            harness.history_summary if harness.session is not None else None,
        )

    return register_tool(
        replace(native_tool(), on_invoke_tool=invoke), domain="core", effect="read"
    )


def _artifact_receipt(role, task_id, call_id, review, params, output, harness, catalog):
    from open_deep_research.tools import tool_result_text
    from open_deep_research.tools.memory import RESULT_PAGE_CHARS

    if role == "report_agent":
        from open_deep_research.workflow.reporting import validate_report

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
        return report.model_dump(mode="json"), tool_result_text({
            "result_id": report.id,
            "research_version": review.research_version,
            "summary": next((line.lstrip("# ").strip()[:300] for line in output.splitlines() if line.strip()), ""),
            "total_chars": len(output),
            "page_chars": RESULT_PAGE_CHARS,
        })

    evidence_calls = sum(
        item.status == "succeeded"
        and item.tool_name in catalog
        and _has_evidence(item.tool_name, get_tool_domain(catalog[item.tool_name]), item.observation)
        for item in harness.results.values()
    )
    result = ResearchResult.model_validate_json(output)
    evidence = evidence_calls > 0
    artifact = ResearchArtifact(
        id=stable_id("RESEARCH", task_id, call_id, result.model_dump_json(), evidence),
        role=role,
        task=params.task.strip(),
        result=result,
        evidence_collected=evidence,
    )
    return artifact.model_dump(mode="json"), tool_result_text({
        "result_id": artifact.id,
        "summary": [finding[:360] for finding in result.findings[:6]],
        "evidence_collected": evidence,
        "evidence_tool_calls": evidence_calls,
        "coverage_gaps": [gap[:300] for gap in result.evidence_gaps[:6]],
    })
