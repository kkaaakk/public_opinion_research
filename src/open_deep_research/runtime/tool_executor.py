"""Admit and observe SDK tool calls and checkpoint Manager tools."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict
from itertools import islice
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
from open_deep_research.runtime.agent_memory import save_memory, tool_result_reference
from open_deep_research.runtime.sdk_context import SpecialistResult
from open_deep_research.tools import tool_result_text
from open_deep_research.workflow.dbos_config import FACT_WRITE_GRACE_SECONDS
from open_deep_research.workflow.execution import (
    RunCancellationRequested,
    finish_owned,
    is_cancellation,
    is_execution_control_failure,
    owned_io,
    persisted_control_error,
    stage_context,
)

if TYPE_CHECKING:
    from open_deep_research.runtime.sdk_context import (
        ObservedToolResult,
        SDKContextHarness,
    )
    from open_deep_research.tools import BusinessTool

LOGGER = logging.getLogger(__name__)
_SOURCE_URL = re.compile(r"https?://[^\s\]\"<>)]+", re.IGNORECASE)
_MAX_EVIDENCE_OUTPUT_CHARS = 24_000
_EVIDENCE_TRUNCATION = "\n[TRUNCATED: evidence exceeded the model-visible tool output limit.]"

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


def _has_evidence(name: str, domain: str, output: str) -> bool:
    # Actor launch, polling and discovery do not produce social evidence.
    name = name.rsplit("__", 1)[-1]
    if domain == "social_media":
        if not re.fullmatch(r"get-dataset-items(?:_\d+)?", name):
            return False
    elif domain not in {"web_search", "rag", "enterprise_information"}:
        return False
    if name.replace("_", "-") in {"list-tools", "search-tools", "find-tools"}:
        return False
    return _contains_evidence(output)


def _contains_evidence(payload: Any) -> bool:
    if isinstance(payload, str):
        payload = payload.strip()
        if not payload or payload.casefold().startswith((
            "no valid search results", "no relevant local knowledge", "no local rag",
            "local rag retrieval is disabled", "local rag search failed:", "local rag index is not ready",
            "error executing tool:", "error:", "no results", "no data",
        )):
            return False
        if re.fullmatch(r"TOOL_[0-9a-f]{64}", payload):
            return False
        try:
            payload = json.loads(payload)
        except ValueError:
            return True
    if isinstance(payload, dict):
        if (
            payload.get("isError") or payload.get("error")
            or payload.get("ok") is False or payload.get("success") is False
            or str(payload.get("status", "")).casefold() in {"error", "failed", "cancelled", "aborted"}
        ):
            return False
        for key in ("structured_content", "items", "results", "Result", "data", "content"):
            if key in payload:
                return _contains_evidence(payload[key])
        return bool(payload.keys() - {
            "status", "runId", "datasetId", "storages", "defaultDatasetId", "isError",
            "ok", "success", "error", "message", "count", "total", "limit", "offset",
            "result_ref", "tool_name", "call_id", "preview", "offloaded", "source_urls",
        })
    if isinstance(payload, list):
        return any(_contains_evidence(item) for item in payload)
    return bool(payload)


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
        self._tool_calls: dict[str, asyncio.Future[str]] = {}
        self._internal_calls = 0

    async def invoke(
        self,
        tool: FunctionTool,
        context: ToolContext[Any],
        arguments: str,
        *,
        drain_on_cancel: bool = False,
    ) -> str:
        """Share an SDK call result locally and checkpoint Manager tools."""
        harness = context.context.harness
        record = harness.start_tool(context)
        if harness.closing:
            record.cancel_uninvoked()
            raise asyncio.CancelledError()

        previous = self._tool_calls.get(record.tool_call_id)
        completion = None
        over_internal_limit = False
        if previous is None:
            completion = asyncio.get_running_loop().create_future()
            self._tool_calls[record.tool_call_id] = completion
            declaration = self.tools.get(record.tool_name)
            if declaration is not None and declaration.internal:
                self._internal_calls += 1
                over_internal_limit = self._internal_calls > 32

        async def execute():
            if previous is not None:
                return await asyncio.shield(previous)
            return await self._perform(
                record, tool, context, arguments, drain_on_cancel, over_internal_limit
            )

        try:
            output = (
                await self._step(harness, record, execute)
                if self.coordination else await execute()
            )
        except BaseException as exc:
            if completion is not None:
                record.cancel_uninvoked(type(exc).__name__)
                completion.set_exception(exc)
                completion.exception()
            raise
        if completion is not None:
            completion.set_result(output)
        return output

    async def wait_for_active_calls(self) -> None:
        """Join callbacks the SDK left running on its exceptional exit."""
        active = [future for future in self._tool_calls.values() if not future.done()]
        if active:
            _, cancellation = await finish_owned(asyncio.gather(*active, return_exceptions=True))
            if cancellation is not None:
                raise cancellation

    async def _step(self, harness: SDKContextHarness, record: ObservedToolResult, execute) -> str:
        """Execute or replay the call under the ``por.manager_tool`` Step.

        A duplicate call ID still consumes its own Step slot while sharing the
        first result, including a result restored from the journal.
        """
        executed = False

        async def invoke_step():
            nonlocal executed
            executed = True
            await execute()
            return asdict(harness.results[record.tool_call_id])

        saved = await DBOS.run_step_async(
            {"name": "por.manager_tool", "preemptible": True}, invoke_step
        )
        if not executed:
            harness.restore_tool(saved)
        return saved["model_output"]

    async def _perform(
        self,
        record: ObservedToolResult,
        tool: FunctionTool,
        context: ToolContext[Any],
        arguments: str,
        drain_on_cancel: bool,
        over_internal_limit: bool,
    ) -> str:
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
            if isinstance(output, SpecialistResult):
                record.artifact = output.artifact
                output = output.model_output
            else:
                output = _result_text(record.tool_name, output)
                if not internal:
                    record.evidence = _has_evidence(declaration.name, declaration.domain, output)
                    output = await self._externalize(harness, record, output)
                if call_id is not None:
                    await scope.observe(
                        "tool", dict(metadata, status="returned", output_chars=len(output)),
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
                record.model_output = "Run cancellation requested."
                return record.model_output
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
            output = (
                f"Error executing tool: invalid {record.tool_name} arguments. Use the declared argument schema."
                if invalid_memory_input else f"Error executing tool: {exc}"
            )
            record.model_output = output
            return output
        else:
            record.status = "succeeded"
            record.model_output = output
            if cancelled_while_running is not None:
                raise cancelled_while_running
            return output
        finally:
            if call_id is not None:
                await self._settle_call(scope.run_id, call_id, record.status)

    async def _externalize(self, harness, record, output: str) -> str:
        if harness.run_id is None or harness.config is None:
            return output
        policy = harness.config.memory
        large = len(output) > policy.tool_result_max_chars
        if not (record.evidence or large):
            return output
        original = {
            "invocation_id": harness.sdk_run_id,
            "call_id": record.tool_call_id,
            "tool_name": record.tool_name,
            "output": output,
        }
        ref = tool_result_reference(harness.run_id, self.role, original)
        await save_memory(harness.run_id, self.role, ref, original)
        record.result_ref = ref
        if record.evidence:
            if len(output) > _MAX_EVIDENCE_OUTPUT_CHARS:
                output = output[:_MAX_EVIDENCE_OUTPUT_CHARS - len(_EVIDENCE_TRUNCATION)].rstrip()
                output += _EVIDENCE_TRUNCATION
            return tool_result_text({"result_ref": ref, "output": output})
        urls = dict.fromkeys(
            match.group()[:384] for match in islice(_SOURCE_URL.finditer(output), 8)
        )
        return tool_result_text({
            "result_ref": ref,
            "tool_name": record.tool_name,
            "preview": output[:policy.tool_result_preview_chars],
            "source_urls": list(urls)[:4],
            "offloaded": True,
        })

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
