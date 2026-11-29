"""Budgeted SDK models and shared admission usage for the Manager and its tools."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from agents import Model
from dbos import DBOS
from dbos import error as dbos_error

from open_deep_research.budget import admit_model_call, merge_budget_usage
from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.llm.generation import (
    ModelOutputError,
    _completion_error,
    metered_model_response,
)
from open_deep_research.runtime.tool_executor import tool_usage
from open_deep_research.workflow.dbos_config import native_client
from open_deep_research.workflow.execution import stage_context

SDK_RUNTIME_VERSION = "sdk-manager-v1"


class MeteredModel(Model):
    """Admit SDK inference and write each physical model receipt."""

    def __init__(self, model):
        self.model = model
        self.model_name = getattr(model, "model_name", type(model).__name__)

    async def get_response(self, *args, **kwargs):
        scope = stage_context.get()
        try:
            admit_model_call({})
            response, usage, completion = await metered_model_response(
                scope.config.research_model if scope else self.model_name,
                lambda identity: self._response(identity, *args, **kwargs),
                max_output_tokens=scope.config.research_model_max_tokens
                if scope
                else None,
            )
        except ModelOutputError as exc:
            raise ModelInvocationError(
                type(exc).__name__, budget_usage=exc.budget_usage
            ) from exc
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
