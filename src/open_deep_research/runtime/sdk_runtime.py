"""Meter physical requests made by the official SDK model."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from agents import FunctionTool, Model
from dbos import DBOS
from dbos import error as dbos_error

from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.llm.generation import (
    ModelOutputError,
    _completion_error,
    _json_instructions,
    metered_model_response,
)
from open_deep_research.models.providers import parse_model_ref, sdk_api_for
from open_deep_research.workflow.dbos_config import native_client
from open_deep_research.workflow.execution import stage_context

SDK_RUNTIME_VERSION = "sdk-manager-v12"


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
        # The SDK fills missing counters with zeros. Journal its raw Usage
        # alongside the normalized response so the end hook can tell them apart.
        model_settings = replace(model_settings, preserve_raw_usage=True)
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

        async def request(durable):
            return await self._response(
                durable,
                system_instructions=system_instructions,
                input=input,
                model_settings=model_settings,
                tools=tools,
                output_schema=output_schema,
                handoffs=handoffs,
                tracing=tracing,
                **kwargs,
            )

        model_ref = self.model_ref or (scope.config.research_model if scope else self.model_name)
        try:
            response, completion = await metered_model_response(model_ref, request)
        except ModelOutputError as exc:
            raise ModelInvocationError(type(exc).__name__) from exc
        if completion.status is not None and (
            error := _completion_error(completion, allow_tool_call=True)
        ):
            raise error
        return response

    async def _response(self, durable, *args, **kwargs):
        if not durable:
            return await self.model.get_response(*args, **kwargs)

        async def wait_for_native_stop():
            client = native_client()
            handle = await client.retrieve_workflow_async(DBOS.workflow_id)
            await client.wait_first_async([handle])

        # DBOSRunner 0.3.0 uses a non-preemptible model Step. Only a native stop
        # can wake this watcher. Persisted cooperative cancellation gates admission.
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
