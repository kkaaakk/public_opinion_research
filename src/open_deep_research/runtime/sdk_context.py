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

from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import (
    estimate_text_tokens,
    resolve_context_capacity,
    truncate_text_to_token_budget,
)
from open_deep_research.observability.telemetry import (
    annotate,
    business_span,
    correlation,
    observed,
    telemetry_enabled,
)
from open_deep_research.runtime.agent_memory import (
    load_memory,
    page,
    references_in,
    research_result_reference,
    tool_result_reference,
)
from open_deep_research.runtime.compaction import summarize_history
from open_deep_research.state import ResearchResult
from open_deep_research.tools import tool_result_text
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

ToolStatus = Literal["pending", "running", "succeeded", "failed", "cancelled", "unobserved"]

# The fixed reason recorded for a call the SDK observed but never handed to
# ToolExecutor. The call is terminal without a result or a tool failure.
NOT_INVOKED = "NotInvoked"


def _require_tool_pairs(items):
    """Reject orphan results. Pending calls stay in the native input view."""
    pending = set()
    seen = set()
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            call_id = item.get("call_id")
            if not call_id or call_id in seen:
                raise SDKContextLimitExceeded("Model input has a duplicate or missing tool call ID")
            seen.add(call_id)
            pending.add(call_id)
        elif kind == "function_call_output":
            call_id = item.get("call_id")
            if call_id not in pending:
                raise SDKContextLimitExceeded("Model input has a tool result without its call")
            pending.remove(call_id)


class SDKContextLimitExceeded(RuntimeError):
    """The protected SDK input cannot fit safely after compaction."""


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
    model_output: str | None = None
    description: str = ""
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
        tokens = {
            key: getattr(response.usage, key)
            for key in ("input_tokens", "output_tokens", "total_tokens")
        }
        started, harness._model_started_at = harness._model_started_at, None
        if harness.config is not None and (items := response.to_input_items()):
            harness._response_starts.append(digest(items[0]))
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
        self._response_starts: list[str] = []
        self._shadow_before = 0
        self.history_summary: dict | None = None
        self._summary_failed_at: int | None = None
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
        """Checkpoint compaction decisions and rebuild pages from tool receipts."""
        if self.closing:
            raise asyncio.CancelledError()
        prepared = None

        async def prepare():
            nonlocal prepared
            prepared = await self.filter_model_input(data)
            return {
                "shadow_before": self._shadow_before,
                "summary": self.history_summary,
                "summary_failed_at": self._summary_failed_at,
            }

        saved = await DBOS.run_step_async(
            {"name": "por.agent_context", "preemptible": True}, prepare
        )
        self.history_summary = saved["summary"]
        self._summary_failed_at = saved["summary_failed_at"]
        self._shadow_before = saved["shadow_before"]
        if prepared is not None:
            return prepared
        original = data.model_data
        window = self._tool_view(original, shadow_before=self._shadow_before)
        if self.history_summary is None:
            return window
        covered = self.history_summary["covered_history_until"]
        if digest(original.input[:covered]) != self.history_summary["prefix_digest"]:
            raise ExecutionControlError("Committed compaction does not match SDK history")
        head, _ = self.history_units(original.input)
        return self._render_input(window, len(head), self.history_summary)

    @staticmethod
    async def filter_model_input(data: CallModelData[AgentContext]) -> ModelInputData:
        """Apply the rolling summary to the model's copy of the SDK input."""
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

    def set_tool_view(self, call: ObservedToolResult, output: Any) -> None:
        """Build the bounded view without altering the SDK's native tool output."""
        if self.config is None or call.result_ref is None:
            return
        policy = self.config.memory
        if call.internal:
            # Memory readers already returned the requested page and cursor.
            content = output["content"]
        elif isinstance(output, ResearchResult):
            content = output.report
            call.model_output = tool_result_text({
                "result_id": call.result_ref,
                "section": "markdown",
                "read_with": "get_research_result",
                "evidence_refs": list(dict.fromkeys(
                    ref for ref in output.evidence_refs if ref in call.evidence_sources
                )),
                "evidence_gaps": output.evidence_gaps,
                **page(content, 0, policy.tool_result_max_chars),
            })
        else:
            content = output
            call.model_output = tool_result_text({
                "result_ref": call.result_ref,
                "tool_name": call.tool_name,
                "read_with": "get_tool_result",
                **page(content, 0, policy.tool_result_max_chars),
            })
        call.description = content[:policy.tool_result_preview_chars]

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

    def _tool_view(self, data: ModelInputData, *, shadow_before: int = 0) -> ModelInputData:
        """Apply first pages and optional old-turn masking to a copy of the input."""
        view = None
        for index, item in enumerate(data.input):
            if item.get("type") != "function_call_output":
                continue
            call = self.results.get(item.get("call_id"))
            if call is None or call.status != "succeeded" or not call.result_ref:
                continue
            output = call.model_output
            if index < shadow_before:
                research = call.result_ref.startswith("RESEARCH_")
                output = tool_result_text({
                    "result_id" if research else "result_ref": call.result_ref,
                    "tool_name": call.tool_name,
                    "read_with": "get_research_result" if research else "get_tool_result",
                    "description": call.description,
                })
            if output is not None and output != item.get("output"):
                if view is None:
                    view = list(data.input)
                view[index] = {**item, "output": output}
        return data if view is None else ModelInputData(input=view, instructions=data.instructions)

    def _render_input(self, data, task_end, summary):
        if summary is None:
            return data
        memory = {
            "role": "user",
            "content": (
                f"<History Summary>\n{summary['text']}\n</History Summary>\n"
                f"<Research Progress>\n{summary['progress']}\n</Research Progress>"
            ),
        }
        covered = summary["covered_history_until"]
        return ModelInputData(
            instructions=data.instructions,
            input=[*data.input[:task_end], memory, *data.input[covered:]],
        )

    def _summary_batch(self, items, eligible, covered, allowance):
        chunks = []
        for start, end in eligible:
            if start < covered:
                continue
            block = dumps(items[start:end])
            cost = estimate_text_tokens(block) + 8
            if cost > allowance:
                break
            chunks.append(block)
            allowance -= cost
            covered = end
        return covered, "\n".join(chunks)

    async def _retain_references(self, summary, batch, prior_text, progress) -> str:
        """Carry readable citations with excerpts from existing records or notes."""
        visible = self.visible_memory()
        previous = "\n".join((prior_text, progress))
        current = summary.rolling_summary + "\n" + summary.research_progress
        carried = {}
        for line in previous.splitlines():
            ref, _, description = line.partition(": ")
            if ref in visible and description:
                carried[ref] = description
        missed = (references_in(batch + "\n" + previous) - references_in(current)) & visible.keys()
        missed.update(ref for ref, description in carried.items() if f"{ref}: {description}" not in current)
        text = summary.rolling_summary
        if not missed:
            return text

        descriptions = {
            call.result_ref: call.description
            for call in self.results.values()
            if call.status == "succeeded" and call.description and call.result_ref in missed
        }
        notes = {}
        for ref in sorted(missed):
            description = descriptions.get(ref) or carried.get(ref)
            if not description and self.run_id:
                role = visible[ref]
                saved = await load_memory(self.run_id, role, ref)
                if saved is not None:
                    if ref.startswith("TOOL_") and tool_result_reference(self.run_id, role, saved) == ref:
                        description = saved["output"]
                    elif ref.startswith("RESEARCH_") and research_result_reference(self.run_id, role, saved) == ref:
                        description = saved["result"]["report"]
            excerpt = (description or "")[:self.config.memory.tool_result_preview_chars]
            notes[ref] = " ".join(excerpt.split()) or "Description unavailable."

        prefix = text + "\nReferences:\n"
        result = prefix + "\n".join(f"{ref}: {description}" for ref, description in notes.items())
        limit = self.config.rolling_compaction_model_max_tokens
        if estimate_text_tokens(result + "\n" + summary.research_progress) > limit:
            identifiers = prefix + "\n".join(f"{ref}: " for ref in notes)
            remaining = limit - estimate_text_tokens(identifiers + "\n" + summary.research_progress)
            shortened = [
                truncate_text_to_token_budget(description, remaining // len(notes))[0]
                for description in notes.values()
            ]
            if all(shortened):
                result = prefix + "\n".join(f"{ref}: {description}" for ref, description in zip(notes, shortened))
        return result

    async def _compact_history(self, data: ModelInputData, agent: Agent[Any]) -> ModelInputData:
        self._shadow_before = 0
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

        previous = self.history_summary
        covered = previous["covered_history_until"] if previous else task_end
        if previous and (
            covered not in {end for _, end in compactable}
            or digest(items[:covered]) != previous["prefix_digest"]
        ):
            # A changed SDK prefix cannot use the old summary's cursor.
            self.history_summary = previous = None
            self._summary_failed_at = None
            covered = task_end

        first_pages = self._tool_view(data)
        window = first_pages
        current = self._render_input(window, task_end, previous)
        estimated = self._estimate(current, agent)
        capacity = resolve_context_capacity(cfg.research_model, cfg.context_capacity_tokens)
        output = getattr(getattr(agent, "model_settings", None), "max_tokens", None) or 0
        hard_limit = capacity - output - 128
        soft_limit = int(hard_limit * policy.compact_threshold)
        eligible = [(lo, hi) for lo, hi in compactable if lo >= covered]
        if policy.compression_enabled and estimated >= soft_limit and eligible:
            self._shadow_before = eligible[-1][1]
            window = self._tool_view(data, shadow_before=self._shadow_before)
            current = self._render_input(window, task_end, previous)
            estimated = self._estimate(current, agent)
        if policy.compression_enabled and estimated >= soft_limit and eligible:
            task_text, _ = truncate_text_to_token_budget(dumps(head), 1500)
            summary_capacity = resolve_context_capacity(cfg.rolling_compaction_model)
            minimum = self._render_input(window, task_end, {
                "text": "", "progress": "", "covered_history_until": eligible[-1][1],
            })
            if self._estimate(minimum, agent) <= hard_limit:
                rolling_estimate = estimated
                while rolling_estimate >= soft_limit:
                    prior_text = previous["text"] if previous else ""
                    progress = previous["progress"] if previous else ""
                    allowance = (
                        summary_capacity - cfg.rolling_compaction_model_max_tokens - 1024
                        - estimate_text_tokens(task_text + prior_text + progress)
                    )
                    # Give the summarizer the first pages so facts behind the
                    # masked descriptions can survive in the semantic summary.
                    end, batch = self._summary_batch(first_pages.input, eligible, covered, allowance)
                    if not batch or self._summary_failed_at == end:
                        break
                    try:
                        with business_span("rolling_compaction", estimated_tokens_before=rolling_estimate):
                            summary = await summarize_history(
                                batch,
                                previous_summary=prior_text,
                                progress_text=progress,
                                task_context=task_text,
                                model_name=cfg.rolling_compaction_model,
                                config=self.runtime_config,
                                max_tokens=cfg.rolling_compaction_model_max_tokens,
                            )
                        text = await self._retain_references(summary, batch, prior_text, progress)
                        if estimate_text_tokens(
                            text + "\n" + summary.research_progress
                        ) > cfg.rolling_compaction_model_max_tokens:
                            raise ValueError("Rolling compaction exceeds the configured output bound")
                        checkpoint = {
                            "text": text,
                            "progress": summary.research_progress,
                            "version": previous["version"] + 1 if previous else 1,
                            "covered_history_until": end,
                            "prefix_digest": digest(items[:end]),
                        }
                        candidate = self._render_input(window, task_end, checkpoint)
                        after = self._estimate(candidate, agent)
                        if after >= rolling_estimate:
                            raise ValueError("Rolling compaction did not reduce the context window")
                    except Exception as exc:
                        if is_execution_control_failure(exc):
                            raise
                        self._summary_failed_at = end
                        await self._observe("harness", stage="rolling_compact", status="failed",
                                            error_type=type(exc).__name__)
                        LOGGER.warning("SDK rolling compaction failed safely (%s)", type(exc).__name__)
                        break
                    before = rolling_estimate
                    previous, covered, rolling_estimate = checkpoint, end, after
                    if after > hard_limit:
                        # More batches may fit. Keep this cursor local until the window is safe.
                        continue
                    await self._observe(
                        "harness", stage="rolling_compact", status="completed",
                        summary_version=checkpoint["version"], covered_history_until=end,
                        estimated_input_tokens_before=before, estimated_input_tokens_after=after,
                    )
                    current, estimated = candidate, after
                    self.history_summary = checkpoint
                    self._summary_failed_at = None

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
        return current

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
    "SDKContextLimitExceeded",
]
