"""SDK context lifecycle for one business Agent invocation.

The SDK owns the agent loop and ToolExecutor owns the durable tool lifecycle.
This harness records the tool results the executor hands back, keeps the native
protocol pairing intact, checkpoints bounded history compaction, and drains the
tool calls it observed when the invocation exits. Exit settlement is ordinary
in-process business handling: it is not a DBOS Step, and its record of which
observed calls were still live is not restored by a replay.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from agents import Agent, FunctionTool, RunConfig, RunContextWrapper, RunHooks, Runner
from agents.items import ModelResponse, TResponseInputItem
from agents.result import RunResult
from agents.run import CallModelData, ModelInputData
from agents.tool import Tool
from agents.tool_context import ToolContext
from dbos import DBOS
from dbos_openai_agents import DBOSRunner

from open_deep_research.budget import (
    ModelBudgetExceeded,
    budget_capture,
    budget_from_sdk_usage,
    capture_budget_usage,
    estimate_text_tokens,
    truncate_text_to_token_budget,
)
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import resolve_context_capacity
from open_deep_research.observability.telemetry import (
    annotate,
    business_span,
    correlation,
    observed,
    telemetry_enabled,
)
from open_deep_research.runtime.agent_memory import (
    JournalSession,
    history_reference,
    load_memory,
    save_memory,
)
from open_deep_research.runtime.compaction import summarize_history
from open_deep_research.web.run_data import digest, dumps
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    is_cancellation,
    is_execution_control_failure,
    native_step_available,
    owned_cleanup,
    stage_context,
)

if TYPE_CHECKING:
    from open_deep_research.runtime.tool_executor import ToolExecutor

LOGGER = logging.getLogger(__name__)

ToolStatus = Literal["running", "succeeded", "failed", "cancelled", "unobserved"]

# The fixed reason recorded for a call the SDK observed but never handed to
# ToolExecutor. Nothing ran, so there is no result and no external effect to
# report; the call is terminal without being a tool failure.
NOT_INVOKED = "NotInvoked"
_SOURCE_URL = re.compile(r"https?://[^\s\]\"<>)]+", re.IGNORECASE)


def _without_assignment(items):
    start = 0
    while start < len(items) and items[start].get("role") == "user":
        start += 1
    return items[start:]


def _require_tool_pairs(items):
    pending = set()
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            call_id = item.get("call_id")
            if not call_id or call_id in pending:
                raise SDKContextLimitExceeded("Model input has a duplicate or missing tool call ID")
            pending.add(call_id)
        elif kind == "function_call_output":
            call_id = item.get("call_id")
            if call_id not in pending:
                raise SDKContextLimitExceeded("Model input has a tool result without its call")
            pending.remove(call_id)
    if pending:
        raise SDKContextLimitExceeded("Model input has a tool call without its result")


class SDKContextLimitExceeded(RuntimeError):
    """The protected SDK input cannot fit safely after compaction."""


@dataclass
class ObservedToolResult:
    """One native tool call and the execution facts the executor reported."""

    sdk_run_id: str
    tool_call_id: str
    tool_name: str
    arguments_json: str
    args: Any
    model_turn: int
    status: ToolStatus = "running"
    observation: Any = None
    error_type: str | None = None
    operation_id: str | None = None
    effect_status: str | None = None
    model_output: str | None = None
    session_ref: str | None = None
    progress: dict | None = None
    summary: dict | None = None


@dataclass(frozen=True)
class SpecialistSettlement:
    artifact: dict
    model_output: str
    session_ref: str | None
    progress: dict | None
    summary: dict | None


@dataclass(frozen=True)
class BatchSettlement:
    """Report live tool calls without claiming durable execution."""

    reason: str
    in_flight_call_ids: tuple[str, ...]
    error_type: str | None = None

    @property
    def succeeded(self) -> bool:
        """Return whether every observed tool call reached a terminal state."""
        return not (self.in_flight_call_ids or self.error_type)


@dataclass(frozen=True)
class AgentContext:
    """Business dependencies carried by the SDK's invocation context."""

    harness: SDKContextHarness
    assignment: str = ""

    @property
    def tool_executor(self) -> ToolExecutor | None:
        return self.harness.tool_executor


class SDKContextHooks(RunHooks[AgentContext]):
    """Route SDK lifecycle observations to the invocation in its context."""

    async def on_tool_start(
        self, context: RunContextWrapper[AgentContext], agent: Agent[Any], tool: Tool
    ) -> None:
        """Observe per-call identity without treating the hook as a batch boundary."""
        if isinstance(context, ToolContext):
            harness = context.context.harness
            recorded = harness.start_tool(context)
            if recorded.operation_id is not None:
                annotate(
                    operation_id=recorded.operation_id,
                    effect_status=recorded.effect_status,
                )
            annotate(tool_call_id=recorded.tool_call_id)
            harness._tool_started_at[context.tool_call_id] = time.monotonic()

    async def on_tool_end(
        self, context: RunContextWrapper[AgentContext],
        agent: Agent[Any],
        tool: Tool,
        result: object,
    ) -> None:
        """Mark unwrapped tools unobserved; never infer success from an end hook."""
        if isinstance(context, ToolContext):
            harness = context.context.harness
            recorded = harness.start_tool(context)
            if recorded.operation_id is not None:
                annotate(
                    operation_id=recorded.operation_id,
                    effect_status=recorded.effect_status,
                )
            if recorded.status == "running":
                harness.record_tool(context, "unobserved", result)
            started = harness._tool_started_at.pop(context.tool_call_id, None)
            await harness._observe(
                "tool_result",
                name=recorded.tool_name,
                tool_call_id=recorded.tool_call_id,
                status=recorded.status,
                **(
                    {"duration_ms": (time.monotonic() - started) * 1000}
                    if started is not None
                    else {}
                ),
            )

    async def on_llm_start(
        self, context: RunContextWrapper[AgentContext],
        agent: Agent[Any],
        system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        """Observe entry to a model turn, before model admission."""
        harness = context.context.harness
        harness.model_turn += 1
        harness._model_started_at = time.monotonic()
        await harness._observe("model_started")

    async def on_llm_end(
        self, context: RunContextWrapper[AgentContext],
        agent: Agent[Any],
        response: ModelResponse,
    ) -> None:
        """Project a completed SDK response, including on DBOS replay."""
        harness = context.context.harness
        usage = budget_from_sdk_usage(response.usage)
        usage["model_calls"] = 1
        capture_budget_usage(usage)
        tokens = {
            key: usage[key]
            for key in ("input_tokens", "output_tokens", "total_tokens")
        }
        started, harness._model_started_at = harness._model_started_at, None
        harness.first_tool_calls.clear()
        for item in response.output:
            if item.type == "function_call":
                harness.first_tool_calls.setdefault(item.name, item.call_id)
        harness.latest_response = response.to_input_items()
        if harness.config is not None and harness.latest_response:
            harness._response_starts.append(digest(harness.latest_response[0]))
        await harness._observe(
            "model_completed",
            **({"usage": tokens} if any(tokens.values()) else {}),
            **(
                {"duration_ms": (time.monotonic() - started) * 1000}
                if started is not None
                else {}
            ),
        )

    async def on_agent_start(
        self, context: RunContextWrapper[AgentContext], agent: Agent[Any]
    ) -> None:
        """Confirm the invocation boundary before any model or local tool runs."""
        harness = context.context.harness
        # Responses spans omit the model name when sensitive data is disabled.
        model = agent.model
        for _ in range(4):
            if isinstance(model, str):
                harness.model_name = model
                break
            model = getattr(model, "model", None)
        harness._agent_started_at = time.monotonic()
        await harness._observe("agent_started")

    async def on_agent_end(
        self, context: RunContextWrapper[AgentContext], agent: Agent[Any], output: Any
    ) -> None:
        """Observe final output; exit settlement remains the caller's responsibility."""
        harness = context.context.harness
        await harness._observe(
            "agent_completed",
            model_calls=harness.model_turn,
            **(
                {"duration_ms": (time.monotonic() - harness._agent_started_at) * 1000}
                if harness._agent_started_at is not None
                else {}
            ),
        )

CONTEXT_HOOKS = SDKContextHooks()


class SDKContextHarness:
    """Bind exactly one SDK invocation to one research role and task.

    ToolExecutor owns tool execution, the ``por.manager_tool`` Step and
    de-duplication; this harness records what it hands back. Decorated
    FunctionTools bound directly to the SDK remain observable but are never
    presumed successful: their error formatter can hide failures.
    """

    def __init__(
        self,
        *,
        role: str,
        task_id: str,
        config: Configuration | None = None,
        runtime_config: Mapping[str, Any] | None = None,
        settlement_timeout: float = 30.0,
        attempt_id: str | None = None,
    ) -> None:
        """Configure one run-local collector for this role invocation."""
        if settlement_timeout <= 0:
            raise ValueError("Settlement timeout must be positive.")
        self.role = str(role)
        self.task_id = str(task_id)
        self.sdk_run_id = (
            f"SDK_{uuid4().hex}"
            if DBOS.workflow_id is None
            else f"SDK_{DBOS.workflow_id}_{self.role}_{self.task_id}"
        )
        if attempt_id is not None:
            self.sdk_run_id += f":{attempt_id}"
        self.settlement_timeout = settlement_timeout
        self.config = config
        self.runtime_config = runtime_config
        self.results: dict[str, ObservedToolResult] = {}
        self.run_id = DBOS.workflow_id if stage_context.get() is not None else None
        self.session: JournalSession | None = None
        self.role_sessions: dict[str, list[str]] = {}
        self.role_progress: dict[str, dict] = {}
        self.progress: dict = {"version": 0, "progress": {}}
        self._progress_calls: set[str] = set()
        self.artifacts: dict[str, tuple[str, dict]] = {}
        self.first_tool_calls: dict[str, str] = {}
        self.protected_tool_call_id: str | None = None
        self.model_turn = 0
        self.last_settlement: BatchSettlement | None = None
        self._response_starts: list[str] = []
        self.raw_history: list[TResponseInputItem] = []
        self.latest_response: list[TResponseInputItem] = []
        self.history_summary: dict | None = None
        self.role_summaries: dict[str, dict] = {}
        self._summary_failed_at: int | None = None
        self._offloaded: dict[str, str] = {}
        # Call IDs whose tool body the executor has entered. A record outside
        # this set was observed by a hook only: no tool ran, so no result,
        # allowance or external effect can exist for it.
        self._executing: set[str] = set()
        self.estimated_input_tokens: int | None = None
        self.tool_executor: ToolExecutor | None = None
        self._started = False
        self._closing = False
        self.model_name: str | None = None
        self._model_started_at: float | None = None
        self._agent_started_at: float | None = None
        self._tool_started_at: dict[str, float] = {}

    async def load_session(self, parent: SDKContextHarness | None = None) -> None:
        refs = []
        if parent is not None:
            self.artifacts = parent.artifacts
            refs = parent.role_sessions.get(self.role, [])
            self.progress = parent.role_progress.get(self.role, self.progress)
            if self.config is not None and self.config.memory.session_enabled:
                self.history_summary = parent.role_summaries.get(self.role)
        if self.run_id is not None and self.config is not None and self.config.memory.session_enabled:
            self.session = await JournalSession.load(self.run_id, self.role, refs)

    def sync_progress(self) -> None:
        for call in self.results.values():
            if (
                call.tool_name == "update_research_progress"
                and call.status == "succeeded"
                and call.tool_call_id not in self._progress_calls
            ):
                self._progress_calls.add(call.tool_call_id)
                self.progress = json.loads(call.observation)

    async def save_session(self) -> str | None:
        if self.session is not None:
            return await self.session.save(self.task_id)
        return None

    @property
    def context(self) -> AgentContext:
        return AgentContext(self)

    async def _observe(self, kind: str, **metadata: Any) -> None:
        """Send metadata at existing SDK/Harness seams; never send content."""
        annotate(**metadata)
        if scope := stage_context.get():
            call_id = metadata.get("tool_call_id") if kind == "tool_result" else None
            if call_id is not None and self.tool_executor is not None:
                call_id = self.tool_executor.observation_call_id(call_id)
            await scope.observe(
                kind,
                dict(
                    role=self.role,
                    invocation_id=self.sdk_run_id,
                    task_id=self.task_id,
                    model_turn=self.model_turn,
                    **metadata,
                ),
                # Sibling tools can finish in a different order after replay.
                # This delivery is idempotent by call ID and uses no native slot.
                call_id=call_id,
            )

    async def durable_filter_model_input(self, data: CallModelData[Any]) -> ModelInputData:
        """Checkpoint the filtered window and summary costs for this turn."""
        self.raw_history = data.model_data.input
        self.latest_response = []
        self.sync_progress()
        try:
            with budget_capture() as usage:
                async def prepare():
                    try:
                        result = await self.filter_model_input(data)
                    except BaseException as exc:
                        exc.budget_usage = usage
                        raise
                    return {
                        "model_input": (
                            None
                            if result is data.model_data
                            else {"input": result.input, "instructions": result.instructions}
                        ),
                        "summary": self.history_summary,
                        "summary_failed_at": self._summary_failed_at,
                        "input_tokens": self.estimated_input_tokens,
                        "usage": usage,
                    }

                saved = await DBOS.run_step_async(
                    {"name": "por.agent_context", "preemptible": True}, prepare
                )
        except BaseException as exc:
            capture_budget_usage(getattr(exc, "budget_usage", usage))
            raise
        capture_budget_usage(saved["usage"])
        self.history_summary = saved["summary"]
        self._summary_failed_at = saved["summary_failed_at"]
        self.estimated_input_tokens = saved["input_tokens"]
        if saved["model_input"] is None:
            return data.model_data
        return ModelInputData(**saved["model_input"])

    def _check(self, context: AgentContext) -> None:
        if context.harness is not self:
            raise ValueError("SDK invocation context does not match this harness.")

    @staticmethod
    async def filter_model_input(data: CallModelData[AgentContext]) -> ModelInputData:
        """Apply the rolling summary to the model's copy of the SDK input."""
        harness = data.context.harness
        harness.raw_history = data.model_data.input
        harness.latest_response = []
        harness.sync_progress()
        return await harness._compact_history(data.model_data, data.agent)

    @property
    def closing(self) -> bool:
        """Return whether the invocation has started its exit settlement."""
        return self._closing

    def start_tool(self, context: ToolContext[Any]) -> ObservedToolResult:
        """Return the single observed record for one native tool call."""
        self._check(context.context)
        call_id = context.tool_call_id
        if not call_id:
            raise ValueError("A native tool call ID is required.")
        existing = self.results.get(call_id)
        if (
            existing is not None
            and existing.tool_name == context.tool_name
            and existing.arguments_json == context.tool_arguments
        ):
            return existing
        try:
            args = json.loads(context.tool_arguments)
        except ValueError:
            args = context.tool_arguments
        if existing is not None:
            if existing.tool_name != context.tool_name or json.dumps(
                existing.args, sort_keys=True
            ) != json.dumps(args, sort_keys=True):
                raise ValueError("Tool call ID was reused for a different invocation.")
            return existing
        result = ObservedToolResult(
            sdk_run_id=self.sdk_run_id,
            tool_call_id=call_id,
            tool_name=context.tool_name,
            arguments_json=context.tool_arguments,
            args=args,
            model_turn=self.model_turn,
        )
        if self._closing:
            # The invocation already began its exit settlement, and the executor
            # refuses new bodies from that point on. A call the SDK announces now
            # cannot run, so it is born terminal instead of appearing as a live
            # record after settlement has reported success.
            self.close_unexecuted(result)
        self.results[call_id] = result
        return result

    def mark_executing(self, call_id: str) -> None:
        """Record that this call reached the executor and its body may run."""
        self._executing.add(call_id)

    def close_unexecuted(
        self, record: ObservedToolResult, error_type: str = NOT_INVOKED
    ) -> bool:
        """Give a call the executor never entered its only truthful terminal state.

        The executor is the only path that can run a business tool, so such a
        call has no result, no admitted allowance and no external operation.
        Leaving it ``running`` either makes settlement wait for an invocation
        that no longer exists or lets settlement report success over a record
        that never reached a terminal state.
        """
        if record.status != "running" or record.tool_call_id in self._executing:
            return False
        record.status, record.observation, record.error_type = (
            "cancelled",
            None,
            error_type,
        )
        return True

    def restore_tool(self, saved: dict[str, Any]) -> None:
        """Restore one committed ``por.manager_tool`` record into this collector."""
        restored = ObservedToolResult(**saved)
        current = self.results.get(restored.tool_call_id)
        if (
            current is None
            or restored.tool_name != current.tool_name
            or restored.arguments_json != current.arguments_json
        ):
            raise ExecutionControlError(
                "Committed tool result does not match this call"
            )
        self.results[restored.tool_call_id] = restored

    def record_tool(
        self,
        context: ToolContext[Any],
        status: ToolStatus,
        observation: Any,
        *,
        error_type: str | None = None,
    ) -> None:
        result = self.start_tool(context)
        if result.status != "running":
            if result.status != status or result.observation != observation:
                raise ValueError("Conflicting duplicate tool result.")
            return
        result.status, result.observation, result.error_type = (
            status,
            copy.deepcopy(observation),
            error_type,
        )

    def history_units(
        self, items: list[TResponseInputItem]
    ) -> tuple[list[TResponseInputItem], list[tuple[int, list[TResponseInputItem]]]]:
        """Partition at observed SDK response boundaries, keeping reasoning with tools.

        Unknown/reordered protocol histories cannot be safely compacted. Preserve
        them for the caller's explicit capacity error instead of guessing pairs.
        """
        starts = {key: index for index, key in enumerate(self._response_starts)}
        if not starts or len(starts) != len(self._response_starts):
            return items, []
        boundaries = [
            (index, turn)
            for index, item in enumerate(items)
            if (turn := starts.get(digest(item))) is not None
        ]
        if not boundaries or [turn for _, turn in boundaries] != list(
            range(len(self._response_starts))
        ):
            return items, []
        units = []
        for offset, (start, turn) in enumerate(boundaries):
            end = (
                boundaries[offset + 1][0]
                if offset + 1 < len(boundaries)
                else len(items)
            )
            units.append((turn, items[start:end]))
        return items[: boundaries[0][0]], units

    @staticmethod
    def can_compact_unit(items: list[TResponseInputItem]) -> bool:
        """Admit complete function-call/output units and their reasoning as one slice."""
        calls = [
            item.get("call_id") for item in items if item.get("type") == "function_call"
        ]
        outputs = [
            item.get("call_id")
            for item in items
            if item.get("type") == "function_call_output"
        ]
        if any(
            not isinstance(call_id, str) or not call_id
            for call_id in [*calls, *outputs]
        ):
            return False
        if sorted(calls) != sorted(outputs) or len(set(calls)) != len(calls):
            return False
        for item in items:
            if item.get("type", "message") not in {
                "message",
                "reasoning",
                "function_call",
                "function_call_output",
            }:
                return False
            if item.get("role") in {"user", "system", "developer"}:
                return False
        return True

    def _estimate(self, data: ModelInputData, agent: Agent[Any]) -> int:
        output_type = getattr(agent, "output_type", None)
        return estimate_text_tokens(dumps({
            "instructions": data.instructions,
            "input": data.input,
            "tools": [
                {"name": tool.name, "description": tool.description, "schema": tool.params_json_schema}
                for tool in agent.tools
            ],
            "output_schema": output_type.model_json_schema()
            if hasattr(output_type, "model_json_schema") else None,
        }))

    def _history_spans(self, items):
        """Map both SDK Session and current Runner turns onto the same input."""
        spans = []
        initial = self.session.initial if self.session else []
        if initial and items[:len(initial)] != initial:
            # The SDK can deduplicate or normalize supplied items. Without a
            # verified prefix, no saved cursor is safe to apply.
            return 0, len(items), []
        offset = 0
        if self.session is not None:
            for batch in self.session.batches:
                start = offset
                offset += len(batch[0])
                for turn in batch[1:]:
                    offset += len(turn)
                    spans.append((start, offset))
                    start = offset

        task_start = offset
        head, local = self.history_units(items[task_start:])
        task_end = task_start + len(head)
        start, offset = task_start, task_end
        for _, unit in local:
            offset += len(unit)
            spans.append((start, offset))
            start = offset
        return task_start, task_end, spans

    def _render_input(self, data, task, preserve, offloaded, summary):
        values = []
        if self.config.memory.working_memory_enabled:
            values.append(("Research Progress", dumps(self.progress)))
        if summary:
            through = summary["covered_history_until"] - 1
            values.append((
                "History Summary",
                summary["text"] + f"\nOriginal history positions 0 through {through} "
                "can be searched with get_history for exact references.",
            ))
        memory = [
            {"role": "user", "content": f"<{label}>\n{value}\n</{label}>"}
            for label, value in values
        ]
        if not memory and not offloaded:
            return data
        until = summary["covered_history_until"] if summary else 0
        task_start, task_end = task
        items = [] if task_end else list(memory)
        for index, item in enumerate(data.input):
            if index >= until or task_start <= index < task_end or index in preserve:
                items.append(offloaded.get(index, item))
            if index + 1 == task_end:
                items.extend(memory)
        return ModelInputData(input=items, instructions=data.instructions)

    async def _offload_results(self, items, spans, preserve):
        replacements = {}
        if self.run_id is None:
            return replacements
        for start, end in spans:
            chunk = items[start:end]
            if not self.can_compact_unit(_without_assignment(chunk)):
                continue
            calls = {item["call_id"]: item for item in chunk if item.get("type") == "function_call"}
            for index, item in enumerate(chunk, start):
                if item.get("type") != "function_call_output" or index in preserve:
                    continue
                call = calls[item["call_id"]]
                tool = self.tool_executor.tools.get(call["name"]) if self.tool_executor else None
                observation = self.results.get(call["call_id"])
                output = item["output"]
                if (
                    not isinstance(output, str) or len(output) < 2400
                    or (tool is not None and tool.internal)
                    or output.startswith(("Error executing tool:", "Local RAG search failed:"))
                    or (observation is not None and observation.status != "succeeded")
                ):
                    continue
                ref = "TOOL_" + digest((call, output))
                preview = self._offloaded.get(ref)
                if preview is None:
                    urls = list(dict.fromkeys(_SOURCE_URL.findall(output)[:8]))
                    preview = dumps({
                        "result_ref": ref,
                        "tool_name": call["name"],
                        "status": "succeeded",
                        "preview": output[:480],
                        "source_urls": [url[:384] for url in urls[:4]],
                        "offloaded": True,
                    })
                    if estimate_text_tokens(preview) >= estimate_text_tokens(output):
                        continue
                    await save_memory(self.run_id, self.role, ref, {
                        "tool_name": call["name"], "call_id": call["call_id"], "output": output,
                    })
                    self._offloaded[ref] = preview
                replacements[index] = {**item, "output": preview}
        return replacements

    def _summary_batch(self, items, spans, offloaded, start, allowance):
        through = start
        chunks = []
        for lo, hi in spans:
            if lo != through or not self.can_compact_unit(_without_assignment(items[lo:hi])):
                break
            references = [offloaded[i]["output"] for i in range(lo, hi) if i in offloaded]
            block = {
                "history_ref": history_reference(lo, items[lo]),
                "items": items[lo:hi],
                "tool_result_references": references,
            }
            raw = dumps(block)
            estimate = estimate_text_tokens(raw) + 8
            if estimate > allowance and not chunks and references:
                block["items"] = [offloaded.get(i, items[i]) for i in range(lo, hi)]
                raw = dumps(block)
                estimate = estimate_text_tokens(raw) + 8
            if estimate > allowance:
                break
            chunks.append(raw)
            allowance -= estimate
            through = hi
        return through, "\n".join(chunks)

    async def _roll_summary(self, items, start, end, compactable, task_text, progress, previous):
        config = self.config
        prior_text = previous["text"] if previous else ""
        anchor = digest(items[:end])
        ref = "SUMMARY_" + digest((self.task_id, start, anchor, previous, progress, task_text))
        if self.run_id is not None:
            existing = (await load_memory(self.run_id, self.role, [ref])).get(ref)
            if existing is not None:
                capture_budget_usage(existing["usage"])
                return existing["summary"]
        scope = stage_context.get()
        # The summary cannot consume the next business model's allowance.
        if scope is not None:
            scope.reserve_report += 1
        try:
            summary, usage = await summarize_history(
                compactable,
                previous_summary=prior_text,
                task_context=task_text,
                model_name=config.rolling_compaction_model,
                config=self.runtime_config,
                max_tokens=config.rolling_compaction_model_max_tokens,
                progress_text=progress,
            )
        finally:
            if scope is not None:
                scope.reserve_report -= 1
        if estimate_text_tokens(summary) > config.rolling_compaction_model_max_tokens:
            raise ValueError("Rolling summary exceeds the configured output bound")
        checkpoint = {
            "text": summary,
            "version": previous["version"] + 1 if previous else 1,
            "covered_history_until": end,
            "prefix_digest": anchor,
        }
        if self.run_id is not None:
            # The slice also retains history from an invocation interrupted
            # before its final Session batch is committed.
            await save_memory(self.run_id, self.role, ref, {
                "summary": checkpoint, "usage": usage, "raw_slice": items[start:end],
            })
        return checkpoint

    async def _compact_history(self, data: ModelInputData, agent: Agent[Any]) -> ModelInputData:
        cfg = self.config
        if cfg is None:
            return data
        items = data.input
        policy = cfg.memory
        task_start, task_end, spans = self._history_spans(items)
        task = (task_start, task_end)
        previous = self.history_summary
        covered = previous["covered_history_until"] if previous else 0
        if covered and (
            covered not in {end for _, end in spans}
            or digest(items[:covered]) != previous["prefix_digest"]
        ):
            # No verified cursor means no omission from this request.
            previous, covered = None, 0
            self.history_summary = None

        old = spans[:-policy.recent_model_turns]
        preserve = {
            index
            for lo, hi in old
            if self.protected_tool_call_id and any(
                item.get("call_id") == self.protected_tool_call_id for item in items[lo:hi]
            )
            for index in range(lo, hi)
        }
        current = self._render_input(data, task, preserve, {}, previous)
        estimated = self._estimate(current, agent)
        model_ref = cfg.final_report_model if self.role == "report_agent" else cfg.research_model
        capacity = resolve_context_capacity(model_ref, cfg.context_capacity_tokens)
        output = getattr(getattr(agent, "model_settings", None), "max_tokens", None) or 0
        scope = stage_context.get()
        if scope is not None and scope.max_model_output_tokens is not None:
            output = scope.max_model_output_tokens
        hard_limit = capacity - output - 128
        soft_limit = int(hard_limit * policy.compact_threshold)
        offloaded = {}
        eligible = [(lo, hi) for lo, hi in old if lo >= covered]
        if policy.compression_enabled and estimated >= hard_limit * policy.offload_threshold:
            offloaded = await self._offload_results(items, eligible, preserve)
            if offloaded:
                current = self._render_input(data, task, preserve, offloaded, previous)
                after = self._estimate(current, agent)
                await self._observe(
                    "harness", stage="offload_results", status="completed",
                    offloaded_results=len(offloaded),
                    estimated_input_tokens_before=estimated, estimated_input_tokens_after=after,
                )
                estimated = after

        if policy.compression_enabled and estimated >= soft_limit and eligible:
            task_text, _ = truncate_text_to_token_budget(dumps(items[task_start:task_end]), 1500)
            progress = dumps(self.progress) if policy.working_memory_enabled else ""
            summary_capacity = resolve_context_capacity(cfg.rolling_compaction_model)
            minimum = self._render_input(data, task, preserve, offloaded, {
                "text": "", "covered_history_until": eligible[-1][1],
            })
            if self._estimate(minimum, agent) <= hard_limit:
                while estimated >= soft_limit:
                    allowance = (
                        summary_capacity - cfg.rolling_compaction_model_max_tokens - 1024
                        - estimate_text_tokens(task_text + progress + (previous["text"] if previous else ""))
                    )
                    end, compactable = self._summary_batch(
                        items, [(lo, hi) for lo, hi in eligible if lo >= covered],
                        offloaded, covered, allowance,
                    )
                    if not compactable or self._summary_failed_at == end:
                        break
                    try:
                        with business_span("rolling_compaction", estimated_tokens_before=estimated):
                            checkpoint = await self._roll_summary(
                                items, covered, end, compactable, task_text, progress, previous
                            )
                        candidate = self._render_input(data, task, preserve, offloaded, checkpoint)
                        after = self._estimate(candidate, agent)
                        if after >= estimated:
                            raise ValueError("Summary did not reduce the context window")
                    except Exception as exc:
                        if not isinstance(exc, ModelBudgetExceeded) and is_execution_control_failure(exc):
                            raise
                        self._summary_failed_at = end
                        await self._observe("harness", stage="rolling_compact", status="failed",
                                            error_type=type(exc).__name__)
                        LOGGER.warning("SDK rolling compaction failed safely (%s)", type(exc).__name__)
                        break
                    await self._observe(
                        "harness", stage="rolling_compact", status="completed",
                        summary_version=checkpoint["version"], covered_history_until=end,
                        estimated_input_tokens_before=estimated, estimated_input_tokens_after=after,
                    )
                    current, estimated, covered, previous = candidate, after, end, checkpoint
                    self.history_summary = checkpoint

        self.estimated_input_tokens = estimated
        if estimated > hard_limit:
            diagnostics = {
                "estimated_input_tokens": estimated, "context_capacity_tokens": capacity,
                "reserved_output_tokens": output, "compact_threshold": policy.compact_threshold,
                "recent_model_turns": policy.recent_model_turns, "eligible_compaction_units": len(eligible),
            }
            raise SDKContextLimitExceeded(
                "Model input cannot fit safely. Its required history cannot be safely discarded. "
                "Original history retained; diagnostics=" + dumps(diagnostics)
            )
        _require_tool_pairs(current.input)
        return current

    async def settle(self, reason: str) -> BatchSettlement:
        """Drain observed tools without replaying any business tool.

        A late, cancellation-resistant tool can outlive the bounded drain; it
        reached the executor, so its record stays live and callers may explicitly
        settle again once it ends. A call the executor never entered cannot end
        that way: it is closed as cancelled before the status is reported, so
        ``succeeded`` always means every observed call reached a terminal state.
        """
        error_type = None
        cancellation = None
        # Exit settlement is the point after which no new tool body may start.
        self._closing = True
        try:
            if self.tool_executor is not None and not await self.tool_executor.drain(
                self.settlement_timeout
            ):
                error_type = "ToolDrainTimeout"
        except asyncio.CancelledError as exc:
            error_type, cancellation = "CancelledError", exc
        except Exception as exc:
            error_type = type(exc).__name__
        # Only the executor can start a tool body, and it always records a
        # terminal state once it does. Anything still unentered here never ran.
        unexecuted = sum(
            1
            for record in self.results.values()
            if self.close_unexecuted(record)
        )
        settlement = BatchSettlement(
            reason=reason,
            in_flight_call_ids=tuple(
                result.tool_call_id
                for result in self.results.values()
                if result.status == "running"
            ),
            error_type=error_type,
        )
        self.last_settlement = settlement
        if not settlement.succeeded and (scope := stage_context.get()):
            scope.unsettled = True
        await self._observe(
            "harness",
            stage="settlement",
            reason=reason,
            status="settled" if settlement.succeeded else "unresolved",
            in_flight_calls=len(settlement.in_flight_call_ids),
            unexecuted_calls=unexecuted,
            **({"error_type": settlement.error_type} if settlement.error_type else {}),
        )
        if cancellation is not None:
            raise cancellation
        return settlement

    async def _settle_owned(self, reason: str) -> BatchSettlement:
        cleanup = asyncio.create_task(self.settle(reason))
        cancelled = False
        while True:
            try:
                settlement = await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                cancelled = True
                if cleanup.cancelled():
                    raise
        if cancelled:
            self.last_settlement = replace(settlement, reason="cancelled")
            raise asyncio.CancelledError()
        return settlement

    @observed("sdk_invocation")
    async def run(
        self,
        agent: Agent[Any],
        input: str | list[TResponseInputItem],
        *,
        run_config: RunConfig | None = None,
        max_turns: int = 10,
    ) -> RunResult:
        """Delegate one invocation to Runner and explicitly settle every exit path."""
        if self._started:
            raise ValueError("Create a fresh harness for each SDK invocation.")
        if agent.handoffs:
            raise ValueError("Each invocation requires a single role without handoffs.")
        if any(
            isinstance(tool, FunctionTool) and tool.tool_output_guardrails
            for tool in agent.tools
        ) or any(server.tool_output_guardrails for server in agent.mcp_servers):
            raise ValueError("Tool output guardrails are unsupported by this harness.")
        config = run_config or RunConfig(
            tracing_disabled=not telemetry_enabled(), trace_include_sensitive_data=False
        )
        if config.call_model_input_filter is not None:
            raise ValueError(
                "The Harness requires its own input filter and client-managed history."
            )
        durable = native_step_available()
        config = replace(
            config,
            call_model_input_filter=self.durable_filter_model_input
            if durable
            else self.filter_model_input,
            tracing_disabled=config.tracing_disabled or not telemetry_enabled(),
            trace_include_sensitive_data=False,
        )
        runner = DBOSRunner if durable else Runner
        await self.load_session()
        async with self.invocation():
            return await runner.run(
                agent,
                input,
                context=self.context,
                hooks=CONTEXT_HOOKS,
                run_config=config,
                max_turns=max_turns,
                session=self.session,
            )

    @asynccontextmanager
    async def invocation(self):
        """Own one SDK invocation's correlation and bounded exit settlement."""
        if self._started:
            raise ValueError("Create a fresh harness for each SDK invocation.")
        self._started = True
        identity = correlation(
            harness=self,
            role=self.role,
            task_id=self.task_id,
            invocation_id=self.sdk_run_id,
        )
        identity.__enter__()
        cleanup_token = None
        try:
            yield
            self._closing = True
            settlement = await self._settle_owned("completed")
            if not settlement.succeeded:
                raise ExecutionControlError("Unsettled SDK tool results")
        except BaseException as exc:
            self._closing = True
            if self._model_started_at is not None:
                # For failed model Steps, the metered error carries the receipt
                # usage. Successful responses are projected by on_llm_end.
                capture_budget_usage(getattr(exc, "budget_usage", None))
            cancelled = is_cancellation(exc)
            reason = "cancelled" if cancelled else "exception"
            if cancelled or is_execution_control_failure(exc):
                cleanup_token = owned_cleanup.set(True)
            try:
                if self.last_settlement is None:
                    await self._settle_owned(reason)
            except BaseException as cleanup_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(
                        f"Context settlement interrupted: {type(cleanup_error).__name__}"
                    )
            try:
                if self._model_started_at is not None:
                    await self._observe(
                        "model_failed",
                        status=reason,
                        error_type=type(exc).__name__,
                        duration_ms=(time.monotonic() - self._model_started_at) * 1000,
                    )
                await self._observe(
                    "agent_failed",
                    status=reason,
                    error_type=type(exc).__name__,
                )
            except BaseException:
                # Observability must not replace the original execution failure.
                pass
            raise
        finally:
            if cleanup_token is not None:
                owned_cleanup.reset(cleanup_token)
            identity.__exit__(None, None, None)


__all__ = [
    "BatchSettlement",
    "ObservedToolResult",
    "SDKContextHarness",
    "SDKContextLimitExceeded",
]
