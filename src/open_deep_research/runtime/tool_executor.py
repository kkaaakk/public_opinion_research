"""Admit and observe SDK tool calls and checkpoint Manager tools."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import asdict, dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agents import FunctionTool
from agents.exceptions import MCPToolCancellationError, ModelBehaviorError
from agents.tool_context import ToolContext
from dbos import DBOS
from dbos import error as dbos_error
from langchain_core.runnables import RunnableConfig

from open_deep_research.budget import BudgetManager, is_search_tool
from open_deep_research.mcp.domain_filter import get_tool_domain
from open_deep_research.runtime.agent_memory import save_memory, tool_result_reference
from open_deep_research.runtime.sdk_context import SpecialistSettlement
from open_deep_research.tools import tool_result_text
from open_deep_research.workflow.execution import (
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


@dataclass(frozen=True)
class _Invocation:
    """One SDK tool call: the facts every Step of that call needs.

    Grouping them keeps the Step, the replay and the drain paths from threading
    seven arguments through each other.
    """

    harness: SDKContextHarness
    record: ObservedToolResult
    tool: FunctionTool
    context: ToolContext[Any]
    arguments: str
    previous: asyncio.Future[Any] | None
    drain_on_cancel: bool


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
            "local rag retrieval is disabled", "local rag search failed:",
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
        self.attempt_id = None if coordination else uuid4().hex
        self._tool_calls: dict[str, asyncio.Future[Any]] = {}
        self._internal_calls: dict[str, int] = {}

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
        declaration = self.tools.get(record.tool_name)
        if declaration is not None and declaration.internal:
            self._internal_calls.setdefault(record.tool_call_id, len(self._internal_calls))
        previous = self._tool_calls.get(record.tool_call_id)
        completion = None
        if previous is None:
            completion = asyncio.get_running_loop().create_future()
            self._tool_calls[record.tool_call_id] = completion
        call = _Invocation(
            harness,
            record,
            tool,
            context,
            arguments,
            previous,
            drain_on_cancel,
        )
        try:
            if self.coordination:
                output = await self._step(call)
            else:
                output = await self._perform(call)
        except BaseException as exc:
            if completion is not None:
                completion.set_exception(exc)
                completion.exception()
            raise
        if completion is not None:
            completion.set_result(output)
        return output

    async def drain(self, timeout: float) -> bool:
        """Wait for in-flight tool calls; ``False`` means the bounded wait expired."""
        in_flight = [call for call in self._tool_calls.values() if not call.done()]
        if not in_flight:
            return True
        _, live = await asyncio.wait(in_flight, timeout=timeout)
        return not live

    async def _step(self, call: _Invocation) -> Any:
        """Execute or replay the call under the ``por.manager_tool`` Step.

        A duplicate call ID still consumes its own Step slot while sharing the
        first result, including a result restored from the journal.
        """
        executed = False

        async def invoke_step():
            nonlocal executed
            executed = True
            await self._perform(call)
            return asdict(call.harness.results[call.record.tool_call_id])

        try:
            record = await DBOS.run_step_async(
                {"name": "por.manager_tool", "preemptible": True}, invoke_step
            )
        except BaseException as exc:
            if not executed and call.previous is None:
                call.harness.close_unexecuted(call.record, type(exc).__name__)
            raise
        if not executed:
            call.harness.restore_tool(record)
        return record["model_output"] or tool_result_text(record["observation"])

    async def _perform(self, call: _Invocation) -> Any:
        """Admit, run and settle one call; never replayed by this function."""
        harness, record = call.harness, call.record
        if call.previous is not None:
            return await asyncio.shield(call.previous)
        # From here on the call may reach the tool body, so settlement must not
        # close its record as never executed even if this coroutine is killed.
        harness.mark_executing(record.tool_call_id)
        call_id = None
        scope = stage_context.get()
        internal = False
        cancelled_while_running = None
        try:
            if harness.closing:
                harness.record_tool(
                    call.context, "cancelled", None, error_type="CancelledError"
                )
                raise asyncio.CancelledError()
            try:
                declaration = self._authorize(record.tool_name)
                internal = declaration.internal
                if internal and self._internal_calls[record.tool_call_id] >= 32:
                    raise _ToolRejected("Too many memory tool calls in this Agent invocation.")
                if scope is not None and (not self.coordination or internal):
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
                        "invocation_id": record.sdk_run_id,
                    }
                    event_id = self.observation_call_id(record.tool_call_id)
                    await scope.observe("tool", dict(metadata, status="started"),
                                        call_id=event_id + ":started")
                invoked = call.tool.on_invoke_tool(call.context, call.arguments)
                if call.drain_on_cancel:
                    output, cancelled_while_running = await finish_owned(asyncio.ensure_future(invoked))
                else:
                    output = await invoked
                if not isinstance(output, SpecialistSettlement):
                    output = _result_text(record.tool_name, output)
                    if not internal:
                        record.evidence = _has_evidence(declaration.name, declaration.domain, output)
                        output = await self._externalize(harness, record, output)
                    if call_id is not None:
                        await scope.observe(
                            "tool", dict(metadata, status="returned"),
                            call_id=event_id + ":returned",
                        )
            except (asyncio.CancelledError, dbos_error.DBOSWorkflowCancelledError):
                harness.record_tool(
                    call.context, "cancelled", None, error_type="CancelledError"
                )
                raise
            except BaseException as exc:
                # Wrapped budget, storage, DBOS and cancellation failures must
                # stop the Agent loop instead of becoming tool failure text.
                if is_execution_control_failure(exc):
                    control = persisted_control_error(exc)
                    harness.record_tool(
                        call.context,
                        "cancelled" if is_cancellation(exc) else "failed",
                        None,
                        error_type=type(control or exc).__name__,
                    )
                    if self.coordination and control is not None and control is not exc:
                        raise control from None
                    raise
                invalid_memory_input = internal and isinstance(exc, ModelBehaviorError)
                if not isinstance(exc, Exception) or (
                    self.coordination and not isinstance(exc, _ToolRejected)
                    and not invalid_memory_input
                ):
                    harness.record_tool(
                        call.context, "failed", None, error_type=type(exc).__name__
                    )
                    raise
                if invalid_memory_input:
                    output = (
                        f"Error executing tool: invalid {record.tool_name} arguments. "
                        "Use the declared argument schema."
                    )
                else:
                    output = f"Error executing tool: {exc}"
                harness.record_tool(
                    call.context,
                    "cancelled"
                    if isinstance(exc, MCPToolCancellationError)
                    else "failed",
                    output,
                    error_type=type(exc).__name__,
                )
                return output
            if isinstance(output, SpecialistSettlement):
                record.model_output = output.model_output
                harness.record_tool(call.context, "succeeded", output.artifact)
                return output.model_output
            harness.record_tool(call.context, "succeeded", output)
            if cancelled_while_running is not None:
                raise cancelled_while_running
            return output
        finally:
            # Only an admitted call has a ledger row to settle.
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
        if not large:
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

    def observation_call_id(self, call_id: str) -> str:
        return (
            f"{self.attempt_id}:{call_id}" if self.attempt_id is not None else call_id
        )

    async def _settle_call(self, run_id, call_id, outcome) -> None:
        """Persist the ledger outcome without masking the tool's result."""
        status = LEDGER_STATUS.get(outcome)
        if status is None:
            return
        try:
            recorded, cancellation = await owned_io(
                BudgetManager.settle_tool, run_id, call_id, status
            )
        except Exception:  # The journal owns the tool outcome.
            LOGGER.warning("Could not record tool call outcome.", exc_info=True)
            return
        if not recorded:
            LOGGER.warning("Tool call receipt was missing when its outcome settled.")
        if cancellation is not None:
            raise cancellation
