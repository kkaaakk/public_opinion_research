"""SDK context lifecycle for one business Agent invocation.

The SDK owns the agent loop and ToolExecutor owns the durable tool lifecycle.
This harness records the tool results the executor hands back, keeps the native
protocol pairing intact, and checkpoints bounded history compaction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from uuid import uuid4

from agents import Agent, FunctionTool, RunConfig, RunContextWrapper, RunHooks, Runner
from agents.items import ModelResponse, TResponseInputItem
from agents.result import RunResult
from agents.run import CallModelData, ModelInputData
from agents.tool import Tool
from agents.tool_context import ToolContext
from dbos import DBOS
from dbos_openai_agents import DBOSRunner

from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import resolve_context_capacity
from open_deep_research.observability.telemetry import (
    annotate,
    business_span,
    correlation,
    observed,
    telemetry_enabled,
)
from open_deep_research.runtime.agent_memory import references_in
from open_deep_research.runtime.compaction import summarize_history
from open_deep_research.web.run_data import digest, dumps
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    agent_execution,
    agent_is_closing,
    finish_owned,
    is_cancellation,
    is_execution_control_failure,
    native_step_available,
    stage_context,
)

if TYPE_CHECKING:
    from open_deep_research.runtime.tool_executor import ToolExecutor

LOGGER = logging.getLogger(__name__)
_SUMMARY_BATCH_MAX_CHARS = 48_000

ToolStatus = Literal["pending", "running", "succeeded", "failed", "cancelled", "unobserved"]

# The fixed reason recorded for a call the SDK observed but never handed to
# ToolExecutor. The call is terminal without a result or a tool failure.
NOT_INVOKED = "NotInvoked"


class _ProgressCheckpoint(TypedDict):
    progress: dict[str, Any]
    covered_history_until: int
    prefix_digest: str


def _require_tool_pairs(items):
    """Reject orphan results. Pending calls stay in the native input view."""
    pending = set()
    seen = set()
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            call_id = item.get("call_id")
            if not call_id or call_id in seen:
                raise ExecutionControlError("Model input has a duplicate or missing tool call ID")
            seen.add(call_id)
            pending.add(call_id)
        elif kind == "function_call_output":
            call_id = item.get("call_id")
            if call_id not in pending:
                raise ExecutionControlError("Model input has a tool result without its call")
            pending.remove(call_id)


@dataclass
class ObservedToolResult:
    """One native tool call and the execution facts the executor reported."""

    tool_call_id: str
    tool_name: str
    arguments_json: str
    model_turn: int
    status: ToolStatus = "pending"
    error_type: str | None = None
    result_ref: str | None = None
    evidence_sources: dict[str, str] = field(default_factory=dict)
    internal: bool = False
    completion: asyncio.Future[Any] | None = field(default=None, repr=False)

    def matches(self, name: str, arguments: str) -> bool:
        if self.tool_name != name:
            return False
        if self.arguments_json == arguments:
            return True
        try:
            return json.dumps(json.loads(self.arguments_json), sort_keys=True) == json.dumps(
                json.loads(arguments), sort_keys=True
            )
        except ValueError:
            return False

    def cancel_uninvoked(self, error_type: str = NOT_INVOKED) -> bool:
        if self.status != "pending":
            return False
        self.status, self.error_type = "cancelled", error_type
        return True


@dataclass(frozen=True)
class AgentContext:
    """Business dependencies carried by the SDK's invocation context."""

    harness: SDKContextHarness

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
            annotate(tool_call_id=recorded.tool_call_id)
            harness._tool_started_at.setdefault(recorded.tool_call_id, time.monotonic())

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
            if recorded.status == "pending":
                recorded.status = "unobserved"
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
        """Observe a completed SDK response, including on DBOS replay."""
        harness = context.context.harness
        raw = response.raw_usage or {}
        tokens = {}
        for key, chat_key in (
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
        ):
            count = getattr(response.usage, key)
            reported = raw.get(key, raw.get(chat_key))
            if type(count) is int and (count > 0 or (
                count == 0 and type(reported) is int and reported == 0
            )):
                tokens[key] = count
        harness.last_input_tokens = tokens.get("input_tokens")
        started, harness._model_started_at = harness._model_started_at, None
        if harness.config is not None and (items := response.to_input_items()):
            harness._response_starts.append(digest(items[0]))
        await harness._observe(
            "model_completed",
            **({"usage": tokens} if tokens else {}),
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
        """Observe the Agent's final output."""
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

    ToolExecutor owns tool execution and the ``por.manager_tool`` Step.
    The Harness records its outcomes and the model's input view. Decorated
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
        attempt_id: str | None = None,
    ) -> None:
        """Configure one run-local collector for this role invocation."""
        self.role = str(role)
        self.task_id = str(task_id)
        self.sdk_run_id = (
            f"SDK_{uuid4().hex}"
            if DBOS.workflow_id is None
            else f"SDK_{DBOS.workflow_id}_{self.role}_{self.task_id}"
        )
        if attempt_id is not None:
            self.sdk_run_id += f":{attempt_id}"
        self.config = config
        self.runtime_config = runtime_config
        self.results: dict[str, ObservedToolResult] = {}
        self.run_id = DBOS.workflow_id if stage_context.get() is not None else None
        self._inherited_memory: dict[str, str] = {}
        self.internal_calls = 0
        self.model_turn = 0
        self.last_input_tokens: int | None = None
        self._response_starts: list[str] = []
        self.progress_checkpoint: _ProgressCheckpoint | None = None
        self._failed_compaction_at: int | None = None
        self.tool_executor: ToolExecutor | None = None
        self._started = False
        self._closing = False
        self.model_name: str | None = None
        self._model_started_at: float | None = None
        self._agent_started_at: float | None = None
        self._tool_started_at: dict[str, float] = {}

    @property
    def context(self) -> AgentContext:
        return AgentContext(self)

    def tool_event_id(self, call_id: str) -> str:
        return f"{self.sdk_run_id}:{call_id}"

    async def _observe(self, kind: str, **metadata: Any) -> None:
        """Send metadata at existing SDK/Harness seams; never send content."""
        annotate(**metadata)
        if scope := stage_context.get():
            call_id = metadata.get("tool_call_id") if kind == "tool_result" else None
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
                call_id=self.tool_event_id(call_id) if call_id is not None else None,
            )

    async def durable_filter_model_input(self, data: CallModelData[Any]) -> ModelInputData:
        """Replay the structured progress at its committed SDK history boundary."""
        if self.closing:
            raise asyncio.CancelledError()
        prepared = None

        async def prepare():
            nonlocal prepared
            prepared = await self.filter_model_input(data)
            return {
                "checkpoint": self.progress_checkpoint,
                "failed_at": self._failed_compaction_at,
            }

        saved = await DBOS.run_step_async(
            {"name": "por.agent_context", "preemptible": True}, prepare
        )
        self.progress_checkpoint = saved["checkpoint"]
        self._failed_compaction_at = saved["failed_at"]
        if prepared is not None:
            return prepared
        original = data.model_data
        checkpoint = self.progress_checkpoint
        if checkpoint is None:
            return original
        head, _ = self.history_units(original.input)
        covered = checkpoint["covered_history_until"]
        if covered <= len(head) or digest(original.input[:covered]) != checkpoint["prefix_digest"]:
            raise ExecutionControlError("Committed compaction does not match SDK history")
        return self._render_input(original, len(head), checkpoint)

    @staticmethod
    async def filter_model_input(data: CallModelData[AgentContext]) -> ModelInputData:
        """Apply research progress to the model's copy of the SDK input."""
        harness = data.context.harness
        if harness.closing:
            raise asyncio.CancelledError()
        return await harness._compact_history(data.model_data, data.agent)

    @property
    def closing(self) -> bool:
        """Return whether the invocation has started its exit settlement."""
        return self._closing or agent_is_closing()

    def start_tool(self, context: ToolContext[Any]) -> ObservedToolResult:
        """Return the single observed record for one native tool call."""
        if context.context.harness is not self:
            raise ValueError("SDK invocation context does not match this harness.")
        call_id = context.tool_call_id
        if not call_id:
            raise ValueError("A native tool call ID is required.")
        existing = self.results.get(call_id)
        if existing is not None:
            if not existing.matches(context.tool_name, context.tool_arguments):
                raise ValueError("Tool call ID was reused for a different invocation.")
            return existing
        result = ObservedToolResult(
            tool_call_id=call_id,
            tool_name=context.tool_name,
            arguments_json=context.tool_arguments,
            model_turn=self.model_turn,
        )
        if self.closing:
            result.cancel_uninvoked()
        self.results[call_id] = result
        return result

    def inherit_memory(self, parent: SDKContextHarness) -> None:
        """Give a specialist a private snapshot of earlier, permitted results."""
        if self.run_id != parent.run_id:
            raise ExecutionControlError("Cannot inherit memory from another Run")
        self._inherited_memory = {
            ref: producer
            for ref, producer in parent.visible_memory(before_turn=parent.model_turn).items()
            if producer == self.role or (
                self.role == "internal_knowledge" and producer == "public_signal"
            )
        }

    def visible_memory(self, *, before_turn: int | None = None) -> dict[str, str]:
        """Resolve authority from committed receipts and the invocation's grants."""
        visible = self._inherited_memory.copy()
        for call in self.results.values():
            if (
                call.status == "succeeded" and not call.internal and call.result_ref
                and (before_turn is None or call.model_turn < before_turn)
            ):
                producer = call.tool_name if call.result_ref.startswith("RESEARCH_") else self.role
                visible[call.result_ref] = producer
                visible.update(call.evidence_sources)
        return visible

    def memory_source(self, ref: str) -> str | None:
        # Sibling Manager calls may complete in any order. Only earlier model
        # turns can have supplied a reference to the current tool arguments.
        before_turn = self.model_turn if self.role == "manager" else None
        return self.visible_memory(before_turn=before_turn).get(ref)

    def research_refs(self) -> list[str]:
        return [
            call.result_ref
            for call in sorted(self.results.values(), key=lambda call: (call.model_turn, call.tool_call_id))
            if call.status == "succeeded" and not call.internal
            and call.result_ref and call.result_ref.startswith("RESEARCH_")
        ]

    def history_units(
        self, items: list[TResponseInputItem]
    ) -> tuple[list[TResponseInputItem], list[tuple[int, list[TResponseInputItem]]]]:
        """Partition at observed SDK response boundaries, keeping reasoning with tools.

        Preserve unknown or reordered protocol histories without guessing pairs.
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

    @staticmethod
    def _render_input(
        data: ModelInputData, task_end: int, checkpoint: _ProgressCheckpoint | None,
    ) -> ModelInputData:
        if checkpoint is None:
            return data
        memory = {
            "role": "user",
            "content": f"<Research Progress>\n{dumps(checkpoint['progress'])}\n</Research Progress>",
        }
        covered = checkpoint["covered_history_until"]
        return ModelInputData(
            instructions=data.instructions,
            input=[*data.input[:task_end], memory, *data.input[covered:]],
        )

    @staticmethod
    def _summary_batch(items, eligible, covered):
        chunks = []
        remaining = _SUMMARY_BATCH_MAX_CHARS
        for start, end in eligible:
            block = dumps(items[start:end])
            size = len(block) + bool(chunks)
            if size > remaining:
                break
            chunks.append(block)
            remaining -= size
            covered = end
        return covered, "\n".join(chunks)

    async def _compact_history(self, data: ModelInputData, agent: Agent[Any]) -> ModelInputData:
        cfg = self.config
        if cfg is None:
            return data
        items = data.input
        _require_tool_pairs(items)
        policy = cfg.memory
        head, units = self.history_units(items)
        task_end = offset = len(head)
        spans = []
        for _, unit in units:
            end = offset + len(unit)
            spans.append((offset, end, self.can_compact_unit(unit)))
            offset = end
        closed_starts = [start for start, _, complete in spans if complete]
        keep_from = (
            closed_starts[max(0, len(closed_starts) - policy.recent_model_turns)]
            if closed_starts else task_end
        )
        compactable = []
        for start, end, complete in spans:
            if not complete or start >= keep_from:
                break
            compactable.append((start, end))

        previous = self.progress_checkpoint
        covered = previous["covered_history_until"] if previous else task_end
        if previous and (
            covered not in {end for _, end in compactable}
            or digest(items[:covered]) != previous["prefix_digest"]
        ):
            # A changed SDK prefix invalidates the progress checkpoint.
            self.progress_checkpoint = previous = None
            self._failed_compaction_at = None
            covered = task_end

        capacity = resolve_context_capacity(cfg.research_model, cfg.context_capacity_tokens)
        input_window = capacity - (agent.model_settings.max_tokens or 0)
        eligible = [(lo, hi) for lo, hi in compactable if lo >= covered]
        usage = self.last_input_tokens
        if not (
            policy.compression_enabled and eligible and usage is not None
            and usage > 0 and usage >= input_window * policy.compact_threshold
        ):
            return self._render_input(data, task_end, previous)

        end, batch = self._summary_batch(items, eligible, covered)
        if not batch or self._failed_compaction_at == end:
            return self._render_input(data, task_end, previous)

        try:
            with business_span("rolling_compaction", last_input_tokens=usage):
                updated = await summarize_history(
                    batch,
                    previous_progress=previous["progress"] if previous else None,
                    task_context=dumps(head),
                    model_name=cfg.rolling_compaction_model,
                    config=self.runtime_config,
                    max_tokens=cfg.rolling_compaction_model_max_tokens,
                )
            progress = updated.model_dump(mode="json")
            refs = references_in(dumps(progress))
            refs.update(
                evidence.ref for finding in updated.findings for evidence in finding.evidence_refs
            )
            if not refs <= self.visible_memory().keys():
                raise ValueError("Research progress contains an unavailable reference")
        except Exception as exc:
            if is_execution_control_failure(exc):
                raise
            self._failed_compaction_at = end
            await self._observe(
                "harness", stage="rolling_compact", status="failed",
                error_type=type(exc).__name__, last_input_tokens=usage,
            )
            LOGGER.warning("SDK rolling compaction failed safely (%s)", type(exc).__name__)
            return self._render_input(data, task_end, previous)

        checkpoint: _ProgressCheckpoint = {
            "progress": progress,
            "covered_history_until": end,
            "prefix_digest": digest(items[:end]),
        }
        await self._observe(
            "harness", stage="rolling_compact", status="completed",
            covered_history_until=end, last_input_tokens=usage,
        )
        self.progress_checkpoint = checkpoint
        self._failed_compaction_at = None
        return self._render_input(data, task_end, checkpoint)

    @observed("sdk_invocation")
    async def run(
        self,
        agent: Agent[Any],
        input: str | list[TResponseInputItem],
        *,
        run_config: RunConfig | None = None,
        max_turns: int = 10,
    ) -> RunResult:
        """Delegate one invocation to the native SDK Runner."""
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
        async with self.invocation():
            return await runner.run(
                agent,
                input,
                context=self.context,
                hooks=CONTEXT_HOOKS,
                run_config=config,
                max_turns=max_turns,
            )

    @asynccontextmanager
    async def invocation(self):
        """Bind one invocation's context and contain detached SDK callbacks."""
        if self._started:
            raise ValueError("Create a fresh harness for each SDK invocation.")
        self._started = True
        with agent_execution(lambda: self._closing), correlation(
            harness=self,
            role=self.role,
            task_id=self.task_id,
            invocation_id=self.sdk_run_id,
        ):
            try:
                yield
            except BaseException as failure:
                self._closing = True
                # SDK 0.24 can raise before cancelled sibling callbacks exit.
                active = [
                    call.completion for call in self.results.values()
                    if call.completion is not None and not call.completion.done()
                ]
                if active:
                    _, cancellation = await finish_owned(asyncio.gather(*active, return_exceptions=True))
                    if cancellation is not None:
                        raise cancellation
                await self._observe_failure(failure)
                raise
            finally:
                self._closing = True
                for record in self.results.values():
                    record.cancel_uninvoked()

    async def _observe_failure(self, failure: BaseException) -> None:
        reason = "cancelled" if is_cancellation(failure) else "exception"
        try:
            if self._model_started_at is not None:
                await self._observe(
                    "model_failed",
                    status=reason,
                    error_type=type(failure).__name__,
                    duration_ms=(time.monotonic() - self._model_started_at) * 1000,
                )
            await self._observe("agent_failed", status=reason, error_type=type(failure).__name__)
        except BaseException:
            # Observability must not replace the original execution failure.
            pass


__all__ = [
    "ObservedToolResult",
    "SDKContextHarness",
]
