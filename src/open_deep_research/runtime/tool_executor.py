"""Admit and observe SDK tool calls and checkpoint Manager tools."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agents import FunctionTool
from agents.exceptions import MCPToolCancellationError, ModelBehaviorError
from agents.tool_context import ToolContext
from dbos import DBOS
from dbos import error as dbos_error
from langchain_core.runnables import RunnableConfig
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.budget import BudgetManager, is_search_tool
from open_deep_research.mcp.domain_filter import get_tool_domain
from open_deep_research.runtime.agent_memory import (
    load_memory,
    page,
    research_result_reference,
    save_memory,
    tool_result_reference,
)
from open_deep_research.state import ResearchResult
from open_deep_research.tools import tool_result_text
from open_deep_research.workflow.dbos_config import FACT_WRITE_GRACE_SECONDS
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    RunCancellationRequested,
    finish_owned,
    is_cancellation,
    is_execution_control_failure,
    owned_io,
    persisted_control_error,
    stage_context,
)
from open_deep_research.workflow.transactions import publish_agent_report

if TYPE_CHECKING:
    from open_deep_research.runtime.sdk_context import (
        ObservedToolResult,
        SDKContextHarness,
    )
    from open_deep_research.tools import BusinessTool

LOGGER = logging.getLogger(__name__)

# The Harness reports what the SDK observed; the ledger stores the durable
# outcome. ``unobserved`` and ``running`` have no outcome and never settle a
# call, so they are absent here instead of defaulting to success.
LEDGER_STATUS = {
    "succeeded": "returned",
    "failed": "failed",
    "cancelled": "cancelled",
}


class _ToolRejected(Exception):
    """Return an ordinary tool error to the model."""


def _result_text(name: str, output: Any) -> str:
    # MCP result errors are checked by the MCP wrapper. Its structured_content
    # contains business data, such as the state of an already started Actor.
    envelope = output
    if isinstance(output, str):
        try:
            envelope = json.loads(output)
        except ValueError:
            pass
    if isinstance(envelope, dict):
        if envelope.get("status") == "cancelled":
            raise MCPToolCancellationError(tool_result_text(output))
        if (
            envelope.get("isError", False) is not False
            or envelope.get("ok") is False
            or envelope.get("success", True) is not True
            or envelope.get("status", "ok")
            not in ("ok", "success", "succeeded", "completed")
        ):
            raise _ToolRejected(tool_result_text(output))
    if (
        name == "rag_search"
        and isinstance(output, str)
        and output.startswith("Local RAG search failed:")
    ):
        raise _ToolRejected(output)
    return tool_result_text(output)


def _first_page(
    harness: SDKContextHarness, record: ObservedToolResult, original: str | ResearchResult,
) -> str | ResearchResult:
    """Format the SDK result after its complete original has been saved."""
    if harness.config is None or record.result_ref is None:
        return original
    if isinstance(original, ResearchResult):
        return tool_result_text({
            "result_id": record.result_ref,
            "section": "markdown",
            "read_with": "get_research_result",
            "evidence_refs": list(dict.fromkeys(
                ref for ref in original.evidence_refs if ref in record.evidence_sources
            )),
            "evidence_gaps": original.evidence_gaps,
            **page(original.report, 0, harness.config.memory.tool_result_max_chars),
        })
    return tool_result_text({
        "result_ref": record.result_ref,
        "tool_name": record.tool_name,
        "read_with": "get_tool_result",
        **page(original, 0, harness.config.memory.tool_result_max_chars),
    })


class ToolExecutor:
    """Share one role's permission, budget and durable tool lifecycle."""

    def __init__(
        self,
        role: str,
        allowed_domains: frozenset[str],
        runtime_config: RunnableConfig,
        tools: dict[str, BusinessTool],
        *,
        coordination: bool = False,
    ):
        self.role = role
        self.allowed_domains = allowed_domains
        self.runtime_config = runtime_config
        self.tools = tools
        self.coordination = coordination

    async def invoke(
        self,
        tool: FunctionTool,
        context: ToolContext[Any],
        arguments: str,
        *,
        drain_on_cancel: bool = False,
    ) -> Any:
        """Share an SDK call result locally and checkpoint Manager tools."""
        harness = context.context.harness
        record = harness.start_tool(context)
        if harness.closing:
            record.cancel_uninvoked()
            raise asyncio.CancelledError()

        previous = record.completion
        completion = None
        over_internal_limit = False
        if previous is None:
            completion = asyncio.get_running_loop().create_future()
            record.completion = completion
            declaration = self.tools.get(record.tool_name)
            if declaration is not None and declaration.internal:
                record.internal = True
                harness.internal_calls += 1
                over_internal_limit = harness.internal_calls > 32

        async def execute():
            if previous is not None:
                return await asyncio.shield(previous), None
            return await self._perform(
                record, tool, context, arguments, drain_on_cancel, over_internal_limit
            )

        try:
            output, report = (
                await self._step(record, context, execute)
                if self.coordination else await execute()
            )
            scope = stage_context.get()
            if completion is not None and scope and record.result_ref and report is not None:
                _, cancellation = await owned_io(
                    publish_agent_report,
                    scope.for_tool(record.tool_name + "_agent", record.tool_call_id),
                    record.tool_name, record.result_ref, report,
                )
                if cancellation is not None:
                    raise cancellation
        except BaseException as exc:
            if completion is not None:
                record.cancel_uninvoked(type(exc).__name__)
                completion.set_exception(exc)
                completion.exception()
            raise
        if completion is not None:
            completion.set_result(output)
        return output

    async def _step(self, record, context, execute) -> tuple[Any, str | None]:
        """Journal the result reference or the output of an already paged read."""

        outcome = None

        async def invoke_step():
            nonlocal outcome
            outcome = await execute()
            ref = record.result_ref if record.status == "succeeded" else None
            return {
                "call_id": record.tool_call_id,
                "name": record.tool_name,
                "arguments": record.arguments_json,
                "status": record.status,
                "error_type": record.error_type,
                "ref": ref,
                "output": outcome[0] if ref is None or record.internal else None,
            }

        saved = await DBOS.run_step_async(
            {"name": "por.manager_tool", "preemptible": True}, invoke_step
        )
        if outcome is not None:
            return outcome
        if saved["call_id"] != record.tool_call_id or not record.matches(saved["name"], saved["arguments"]):
            raise ExecutionControlError("Committed tool result does not match this call")
        record.result_ref = saved["ref"]
        record.error_type = saved["error_type"]
        harness = context.context.harness
        report = None
        if record.result_ref is None or record.internal:
            if record.result_ref and harness.memory_source(record.result_ref) is None:
                raise ExecutionControlError("Committed memory page is unavailable")
            output = saved["output"]
        else:
            research = record.result_ref.startswith("RESEARCH_")
            producer = record.tool_name if research else self.role
            reference = research_result_reference if research else tool_result_reference
            value = await load_memory(harness.run_id, producer, record.result_ref)
            if (
                value is None or value["call_id"] != record.tool_call_id
                or reference(harness.run_id, producer, value) != record.result_ref
            ):
                raise ExecutionControlError("Committed tool result is unavailable")
            if research:
                record.evidence_sources = value["evidence_sources"]
                original = ResearchResult.model_validate(value["result"])
                report = original.report
            else:
                original = value["output"]
            output = _first_page(harness, record, original)
        record.status = saved["status"]
        return output, report

    async def _perform(
        self,
        record: ObservedToolResult,
        tool: FunctionTool,
        context: ToolContext[Any],
        arguments: str,
        drain_on_cancel: bool,
        over_internal_limit: bool,
    ) -> tuple[Any, str | None]:
        """Admit, run and settle one call; never replayed by this function."""
        harness = context.context.harness
        if harness.closing:
            record.cancel_uninvoked()
            raise asyncio.CancelledError()
        record.status = "running"
        call_id = None
        scope = stage_context.get()
        internal = False
        cancelled_while_running = None
        report = None
        try:
            declaration = self._authorize(record.tool_name)
            internal = declaration.internal
            if internal and over_internal_limit:
                raise _ToolRejected("Too many memory tool calls in this Agent invocation.")
            if scope is not None and self.coordination and not internal:
                _, cancellation = await owned_io(
                    BudgetManager.admit_agent, scope, DBOS.workflow_id, DBOS.executor_id
                )
                if cancellation is not None:
                    raise cancellation
            elif scope is not None:
                call_id, cancellation = await owned_io(
                    BudgetManager.admit_tool,
                    scope,
                    DBOS.workflow_id,
                    DBOS.executor_id,
                    record.tool_name,
                    search=is_search_tool(record.tool_name, declaration),
                    internal=internal,
                )
                if cancellation is not None:
                    raise cancellation
                metadata = {
                    "role": self.role,
                    "name": record.tool_name,
                    "tool_call_id": record.tool_call_id,
                    "invocation_id": harness.sdk_run_id,
                }
                event_id = harness.tool_event_id(record.tool_call_id)
                await scope.observe("tool", dict(metadata, status="started"),
                                    call_id=event_id + ":started")
            if harness.closing:
                raise asyncio.CancelledError()
            invoked = tool.on_invoke_tool(context, arguments)
            if drain_on_cancel:
                output, cancelled_while_running = await finish_owned(asyncio.ensure_future(invoked))
            else:
                output = await invoked
            if internal:
                if isinstance(output, Mapping):
                    record.result_ref = output.get("result_ref") or output.get("result_id")
                output = tool_result_text(output)
            else:
                if isinstance(output, ResearchResult):
                    report = output.report
                else:
                    output = _result_text(record.tool_name, output)
                await self._save_output(harness, record, output)
                output = _first_page(harness, record, output)
            if call_id is not None:
                displayed = output.model_dump_json() if isinstance(output, ResearchResult) else output
                await scope.observe(
                    "tool", dict(metadata, status="returned", output_chars=len(displayed)),
                    call_id=event_id + ":returned"
                )
        except BaseException as exc:
            # SDK-wrapped control failures abort the Agent; ordinary tool errors
            # remain model-visible so it can correct arguments or retry.
            control_failure = is_execution_control_failure(exc)
            control = persisted_control_error(exc) if control_failure else None
            if isinstance(control, RunCancellationRequested):
                # Raising from a FunctionTool would cancel already admitted
                # siblings. The next model admission or business boundary stops the Run.
                record.error_type = type(control).__name__
                record.status = "cancelled"
                return "Run cancellation requested.", None
            record.error_type = (
                "CancelledError"
                if isinstance(exc, (asyncio.CancelledError, dbos_error.DBOSWorkflowCancelledError))
                else type(control or exc).__name__
            )
            record.status = (
                "cancelled" if is_cancellation(exc) or isinstance(exc, MCPToolCancellationError)
                else "failed"
            )
            invalid_memory_input = internal and isinstance(exc, ModelBehaviorError)
            if control_failure or not isinstance(exc, Exception) or (
                self.coordination and not isinstance(exc, _ToolRejected) and not invalid_memory_input
            ):
                if self.coordination and control is not None and control is not exc:
                    raise control from None
                raise
            return (
                f"Error executing tool: invalid {record.tool_name} arguments. Use the declared argument schema."
                if invalid_memory_input else f"Error executing tool: {exc}",
                None,
            )
        else:
            record.status = "succeeded"
            if cancelled_while_running is not None:
                raise cancelled_while_running
            return output, report
        finally:
            if call_id is not None:
                await self._settle_call(scope.run_id, call_id, record.status)

    async def _save_output(self, harness, record, output) -> None:
        if harness.run_id is None:
            return
        value = {
            "invocation_id": harness.sdk_run_id,
            "call_id": record.tool_call_id,
        }
        if isinstance(output, ResearchResult):
            producer = record.tool_name
            value.update(result=output.model_dump(mode="json"), evidence_sources=record.evidence_sources)
            ref = research_result_reference(harness.run_id, producer, value)
        else:
            producer = self.role
            value.update(tool_name=record.tool_name, output=output)
            ref = tool_result_reference(harness.run_id, producer, value)
        await save_memory(harness.run_id, producer, ref, value)
        record.result_ref = ref

    def _authorize(self, name: str) -> BusinessTool:
        # Registration filters each role's tools; re-read the current domain at
        # invocation so a tool cannot keep running after its policy is revoked.
        tool = self.tools.get(name)
        if tool is None or get_tool_domain(tool) not in self.allowed_domains:
            raise _ToolRejected(
                f"Tool {name!r} is no longer authorized for {self.role}."
            )
        return tool

    async def _settle_call(self, run_id, call_id, outcome) -> None:
        """Persist the ledger outcome without masking the tool's result."""
        status = LEDGER_STATUS.get(outcome)
        if status is None:
            return

        async def commit():
            deadline = time.monotonic() + FACT_WRITE_GRACE_SECONDS
            while True:
                try:
                    return await asyncio.to_thread(
                        BudgetManager.settle_tool, run_id, call_id, status
                    )
                except SQLAlchemyError:
                    if time.monotonic() >= deadline:
                        raise
                    await asyncio.sleep(0.5)

        try:
            recorded, cancellation = await finish_owned(asyncio.create_task(commit()))
        except Exception:  # The journal owns the tool outcome.
            LOGGER.warning("Could not record tool call outcome.", exc_info=True)
            return
        if not recorded:
            LOGGER.warning("Tool call receipt was missing when its outcome settled.")
        if cancellation is not None:
            raise cancellation
