"""Budgeted SDK models and shared admission usage for the Manager and its tools."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from typing import Any

from agents import FunctionTool, Model
from dbos import DBOS
from dbos import error as dbos_error

from open_deep_research.budget import (
    MANAGER_REPORT_RESERVE,
    DeliveryReserveReached,
    admit_model_call,
    estimate_text_tokens,
    merge_budget_usage,
)
from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.llm.generation import (
    ModelOutputError,
    _completion_error,
    _json_instructions,
    metered_model_response,
)
from open_deep_research.models.providers import parse_model_ref, sdk_api_for
from open_deep_research.runtime.tool_executor import tool_usage
from open_deep_research.workflow.dbos_config import native_client
from open_deep_research.workflow.execution import stage_context

SDK_RUNTIME_VERSION = "sdk-manager-v4"


class MeteredModel(Model):
    """Admit SDK inference and write each physical model receipt."""

    def __init__(self, model, model_ref=None, config=None):
        self.model = model
        self.model_name = getattr(model, "model_name", type(model).__name__)
        self.model_ref = model_ref
        ref = parse_model_ref(model_ref) if model_ref else None
        self.deepseek_chat = bool(
            ref
            and ref.provider == "deepseek"
            and sdk_api_for(ref, config) == "chat_completions"
        )

    async def get_response(
        self,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        **kwargs,
    ):
        scope = stage_context.get()
        max_tokens = model_settings.max_tokens
        if scope is not None and scope.max_model_output_tokens is not None:
            max_tokens = scope.max_model_output_tokens
        if self.deepseek_chat:
            # Preserve the SDK's native schemas and validation. The standard
            # DeepSeek Chat endpoint uses JSON mode and non-beta tool schemas.
            tools = [
                replace(tool, strict_json_schema=False)
                if isinstance(tool, FunctionTool)
                else tool
                for tool in tools
            ]
            if output_schema is not None:
                system_instructions = (
                    (system_instructions or "") + "\n\n"
                    "This instruction describes the final answer. Use the supplied tools when needed.\n"
                    + _json_instructions(output_schema)
                )
                model_settings = replace(
                    model_settings,
                    extra_args={
                        **(model_settings.extra_args or {}),
                        "response_format": {"type": "json_object"},
                    },
                )
                # Passing both options makes the SDK Chat adapter reject the
                # duplicate response_format. Runner still owns the output schema.
                output_schema = None

        async def request(identity):
            return await self._response(
                identity,
                system_instructions=system_instructions,
                input=input,
                model_settings=replace(
                    model_settings,
                    max_tokens=attempt.max_model_output_tokens
                    if attempt is not None
                    else max_tokens,
                ),
                tools=tools,
                output_schema=output_schema,
                handoffs=handoffs,
                tracing=tracing,
                **kwargs,
            )

        def estimate_input():
            if scope is None or scope.config.max_input_tokens is None:
                return 0
            return estimate_text_tokens(
                json.dumps(
                    [system_instructions, input, [
                        tool.params_json_schema for tool in tools if isinstance(tool, FunctionTool)
                    ]],
                    ensure_ascii=False,
                    default=str,
                )
            )

        async def metered_request():
            return await metered_model_response(
                self.model_ref or (scope.config.research_model if scope else self.model_name),
                request,
                max_output_tokens=max_tokens,
            )

        attempt = token = None
        optional_report_tools = bool(scope is not None and scope.name == "report_agent" and tools)
        if scope is not None:
            attempt = replace(
                scope,
                estimated_model_input_tokens=estimate_input(),
                max_model_output_tokens=max_tokens,
                reserve_report=MANAGER_REPORT_RESERVE if optional_report_tools else scope.reserve_report,
            )
            token = stage_context.set(attempt)
        try:
            admit_model_call({})
            try:
                response, usage, completion = await metered_request()
            except DeliveryReserveReached as exc:
                if not optional_report_tools or getattr(exc, "budget_usage", None) is not None:
                    raise
                # Admission denied the optional tool turn before any paid
                # request. Use the held drafting turn with the Report evidence.
                tools = []
                model_settings = replace(model_settings, tool_choice=None, parallel_tool_calls=None)
                system_instructions = (
                    (system_instructions or "") + "\nProduce the complete Markdown report now "
                    "from the assignment and any evidence already available."
                )
                attempt.reserve_report = scope.reserve_report
                attempt.estimated_model_input_tokens = estimate_input()
                response, usage, completion = await metered_request()
        except ModelOutputError as exc:
            raise ModelInvocationError(
                type(exc).__name__, budget_usage=exc.budget_usage
            ) from exc
        finally:
            if token is not None:
                scope.unsettled |= attempt.unsettled
                stage_context.reset(token)
        if completion.status is not None and (
            error := _completion_error(completion, allow_tool_call=True)
        ):
            error.budget_usage = usage
            raise error
        return response

    async def _response(self, identity, *args, **kwargs):
        if identity is None:
            return await self.model.get_response(*args, **kwargs)

        async def wait_for_native_stop():
            client = native_client()
            handle = await client.retrieve_workflow_async(DBOS.workflow_id)
            await client.wait_first_async([handle])

        # The official runner's model Step is not preemptible in 0.3.0.
        # Keep its checkpoint and use DBOS's terminal wait for provider cancellation.
        response = asyncio.create_task(self.model.get_response(*args, **kwargs))
        stop = asyncio.create_task(wait_for_native_stop())
        try:
            done, _ = await asyncio.wait(
                (response, stop), return_when=asyncio.FIRST_COMPLETED
            )
            if response in done:
                return response.result()
            stop.result()
            raise dbos_error.DBOSWorkflowCancelledError("Native execution stopped")
        finally:
            for task in (response, stop):
                if not task.done():
                    task.cancel()
            await asyncio.gather(response, stop, return_exceptions=True)

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError("Durable business Agents use DBOSRunner.run")


@dataclass
class RunBudget:
    """Project the Run's usage delta for local model and tool admission."""

    initial: dict[str, Any]
    delta: dict[str, Any] = field(default_factory=dict)

    def projected(self) -> dict[str, Any]:
        """Project cumulative admission usage without submitting the baseline."""
        return merge_budget_usage(self.initial, self.delta)

    def add(self, usage: Any) -> None:
        """Merge one actual usage delta with the existing accounting rules."""
        merged = merge_budget_usage(self.delta, usage)
        self.delta.clear()
        self.delta.update(merged)
        local = tool_usage.get()
        if local is not None:
            merged = merge_budget_usage(local, usage)
            local.clear()
            local.update(merged)
