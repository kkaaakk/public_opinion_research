"""Bounded text and structured generation through the SDK Model interface."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from typing import Any, TypeVar

from agents import (
    AgentOutputSchema,
    ModelSettings,
    ModelTracing,
    TResponseInputItem,
    get_current_trace,
    trace,
)
from agents.exceptions import ModelBehaviorError
from agents.items import ItemHelpers, ModelResponse
from dbos import DBOS
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage
from pydantic import BaseModel

from open_deep_research.budget import TOKEN_FIELDS, BudgetManager, model_usage
from open_deep_research.llm.errors import ModelInvocationError, is_token_limit_exceeded
from open_deep_research.models.providers import parse_model_ref, sdk_api_for
from open_deep_research.models.sdk import (
    ProviderCompletion,
    observe_provider_completion,
    sdk_model,
)
from open_deep_research.observability.telemetry import telemetry_enabled

Output = TypeVar("Output", bound=BaseModel)
ModelInput = str | list[TResponseInputItem]
UsageObserver = Callable[[dict[str, Any]], None]
TRUNCATED_MODEL_OUTPUT = "Model output was truncated"
EMPTY_MODEL_OUTPUT = "Model returned empty output"


class ModelOutputError(ValueError):
    """A provider returned an unusable result for a bounded generation."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def _completion_error(
    completion: ProviderCompletion, *, allow_tool_call: bool = False
) -> ModelOutputError | None:
    if completion.status in {"length", "max_tokens"} or (
        completion.status == "incomplete" and completion.reason == "max_output_tokens"
    ):
        return ModelOutputError(TRUNCATED_MODEL_OUTPUT, retryable=True)
    if completion.status == "content_filter" or completion.reason == "content_filter":
        return ModelOutputError("Model refused the request")
    if completion.status in {"stop", "completed"} or (
        allow_tool_call and completion.status == "tool_calls"
    ):
        return None
    return ModelOutputError("Provider did not confirm model completion")


async def metered_model_response(
    model_ref: str,
    request: Callable[[bool], Awaitable[ModelResponse]],
    *,
    on_usage: UsageObserver | None = None,
) -> tuple[ModelResponse, ProviderCompletion]:
    """Admit and settle a physical request within its owning execution boundary."""
    from open_deep_research.workflow.execution import (
        agent_is_closing,
        is_cancellation,
        is_execution_control_failure,
        owned_io,
        stage_context,
    )

    if agent_is_closing():
        raise asyncio.CancelledError()
    scope = stage_context.get()
    call_id = None
    with observe_provider_completion() as completion:
        status = "returned"
        try:
            if scope is not None:
                call_id, cancellation = await owned_io(
                    BudgetManager.admit_model, scope, DBOS.workflow_id, DBOS.executor_id
                )
                if cancellation is not None or agent_is_closing():
                    raise cancellation or asyncio.CancelledError()
            response = await request(scope is not None)
            _retain_response_usage(response, completion)
        except BaseException as exc:
            status = "cancelled" if is_cancellation(exc) else "failed"
            if not isinstance(exc, Exception) or is_execution_control_failure(exc):
                raise
            error = (
                _completion_error(completion, allow_tool_call=True)
                if isinstance(exc, ModelBehaviorError) and completion.status is not None
                else None
            )
            raise (error or ModelInvocationError(
                type(exc).__name__,
                context_limit=is_token_limit_exceeded(exc, model_ref),
            )) from exc
        finally:
            usage = model_usage(completion.usage, complete=completion.usage_complete)
            if call_id is not None:
                await BudgetManager.settle_model(scope.run_id, call_id, status, usage)
            elif scope is None and on_usage is not None:
                on_usage(usage)
        return response, completion


def _retain_response_usage(response: ModelResponse, completion: ProviderCompletion) -> None:
    """Keep provider details absent from some SDK-normalized responses."""
    usage = response.usage
    if provider_usage := completion.usage:
        for field in TOKEN_FIELDS:
            if not getattr(usage, field):
                setattr(usage, field, getattr(provider_usage, field))
        for kind, fields in (
            ("input", ("cached_tokens", "cache_write_tokens")),
            ("output", ("reasoning_tokens",)),
        ):
            details = getattr(usage, f"{kind}_tokens_details")
            provider_details = getattr(provider_usage, f"{kind}_tokens_details")
            for field in fields:
                count = getattr(provider_details, field, 0)
                if count > (getattr(details, field, 0) or 0):
                    setattr(details, field, count)
    completion.usage = usage


def _completed_text(
    response: ModelResponse, completion: ProviderCompletion, function_name: str | None
) -> str:
    if any(ItemHelpers.extract_refusal(item) for item in response.output):
        raise ModelOutputError("Model refused the request")
    if error := _completion_error(completion, allow_tool_call=bool(function_name)):
        raise error
    if any(
        isinstance(item, ResponseOutputMessage) and item.status != "completed"
        for item in response.output
    ):
        raise ModelOutputError("Provider did not confirm model completion")
    if function_name:
        arguments = [
            item.arguments
            for item in response.output
            if isinstance(item, ResponseFunctionToolCall) and item.name == function_name
        ]
        if len(arguments) != 1:
            raise ModelOutputError(
                "Expected one structured function response", retryable=True
            )
        text = arguments[0]
    else:
        text = "".join(ItemHelpers.extract_text(item) or "" for item in response.output)
    if not text.strip():
        raise ModelOutputError(EMPTY_MODEL_OUTPUT, retryable=True)
    return text


async def _generate(
    model_ref: str,
    input: ModelInput,
    *,
    schema: AgentOutputSchema | None = None,
    config: Mapping[str, Any] | None,
    max_tokens: int | None,
    component: str,
    api_key: str | None = None,
    attempts: int = 1,
    extra_body: dict[str, Any] | None = None,
    on_usage: UsageObserver | None = None,
) -> Any:
    from open_deep_research.workflow.execution import (
        native_step_available,
        stage_context,
    )

    if attempts < 1:
        raise ValueError("Model generation requires at least one attempt")
    ref = parse_model_ref(model_ref)
    chat = sdk_api_for(ref, config) == "chat_completions"
    settings = ModelSettings(
        max_tokens=max_tokens, extra_body=extra_body, store=None if chat else False
    )
    instructions = function_name = None
    wire_schema = schema
    if chat and ref.provider in {"volcengine", "anthropic"} and max_tokens is not None:
        # The previous Ark writer capped the answer AND reasoning via this field.
        settings.max_tokens = None
        settings.extra_args = {"max_completion_tokens": max_tokens}
    if schema and chat:
        if ref.provider in {"deepseek", "groq", "mistralai", "cohere"}:
            wire_schema = None
            json_format: dict[str, Any] = {"type": "json_object"}
            if ref.provider == "cohere":
                json_format["schema"] = schema.json_schema()
            settings.extra_args = {"response_format": json_format}
            instructions = _json_instructions(schema)
            if ref.provider == "deepseek" and ref.model.startswith(
                ("deepseek-flash", "deepseek-v4-", "deepseek-reasoner")
            ):
                settings.extra_body = {
                    **(extra_body or {}),
                    "thinking": {"type": "disabled"},
                }
        elif ref.provider in {"volcengine", "anthropic"}:
            # Ark endpoint IDs and older Claude models support forced function
            # output. The function carries a result only and is never executed.
            wire_schema = None
            if ref.provider == "anthropic" and (extra_body or {}).get("thinking"):
                # Claude disallows forced tools with manual extended thinking.
                instructions = _json_instructions(schema)
            else:
                function_name = schema.name()
                settings.extra_args = {
                    **(settings.extra_args or {}),
                    "tool_choice": {
                        "type": "function",
                        "function": {"name": function_name},
                    },
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": function_name,
                                "parameters": schema.json_schema(),
                            },
                        }
                    ],
                }

    async def execute() -> tuple[str, tuple[str, bool] | None]:
        async with sdk_model(model_ref, config=config, api_key=api_key) as model:
            enabled = telemetry_enabled()
            observing = (
                trace(component)
                if enabled and get_current_trace() is None
                else nullcontext()
            )

            async def request(_durable):
                scope = stage_context.get()
                seconds = (
                    max(0, scope.expires_at - time.time())
                    if scope is not None and scope.expires_at is not None
                    else None
                )
                with observing:
                    async with asyncio.timeout(seconds):
                        return await model.get_response(
                            system_instructions=instructions,
                            input=input,
                            model_settings=settings,
                            tools=[],
                            output_schema=wire_schema,
                            handoffs=[],
                            tracing=(
                                ModelTracing.ENABLED_WITHOUT_DATA
                                if enabled
                                else ModelTracing.DISABLED
                            ),
                            previous_response_id=None,
                            conversation_id=None,
                            prompt=None,
                        )

            try:
                response, completion = await metered_model_response(
                    model_ref, request, on_usage=on_usage
                )
                return _completed_text(response, completion, function_name), None
            except ModelOutputError as exc:
                # Replay must reach the same retry decision without sending it again.
                return "", (str(exc), exc.retryable)

    for attempt in range(attempts):
        text, invalid = (
            await DBOS.run_step_async({"name": "por.llm", "preemptible": True}, execute)
            if native_step_available()
            else await execute()
        )
        if invalid is not None:
            reason, retryable = invalid
            if retryable and attempt + 1 < attempts:
                continue
            raise ModelOutputError(reason, retryable=retryable)
        if schema is None:
            return text
        try:
            return schema.validate_json(text)
        except ModelBehaviorError:
            if attempt + 1 == attempts:
                raise ModelOutputError(f"Invalid structured output for {schema.name()}") from None


def _json_instructions(schema: AgentOutputSchema) -> str:
    return (
        "Return one JSON object matching this schema, with no prose or code fences:\n"
        + json.dumps(schema.json_schema(), ensure_ascii=False, separators=(",", ":"))
    )


async def generate_text(
    model_ref: str,
    input: ModelInput,
    *,
    config: Mapping[str, Any] | None = None,
    max_tokens: int | None = None,
    component: str = "generate_text",
    api_key: str | None = None,
    on_usage: UsageObserver | None = None,
) -> str:
    """Generate complete text, with optional standalone Usage observations."""
    return await _generate(
        model_ref,
        input,
        config=config,
        max_tokens=max_tokens,
        component=component,
        api_key=api_key,
        on_usage=on_usage,
    )


async def generate_structured(
    model_ref: str,
    input: ModelInput,
    schema: type[Output],
    *,
    config: Mapping[str, Any] | None = None,
    max_tokens: int | None = None,
    component: str = "generate_structured",
    max_attempts: int = 1,
    extra_body: dict[str, Any] | None = None,
    on_usage: UsageObserver | None = None,
) -> Output:
    """Return locally validated Pydantic output after bounded attempts."""
    # Some business models have defaults for omitted fields. Let their
    # Pydantic validators own that contract across providers.
    return await _generate(
        model_ref,
        input,
        schema=AgentOutputSchema(schema, strict_json_schema=False),
        config=config,
        max_tokens=max_tokens,
        component=component,
        attempts=max_attempts,
        extra_body=extra_body,
        on_usage=on_usage,
    )


def generate_text_sync(
    model_ref: str,
    input: ModelInput,
    *,
    config: Mapping[str, Any] | None = None,
    api_key: str | None = None,
    max_tokens: int | None = None,
    component: str = "generate_text",
    extra_body: dict[str, Any] | None = None,
    on_usage: UsageObserver | None = None,
) -> str:
    """Use the same SDK generation path from synchronous callers."""
    from open_deep_research.workflow.execution import (
        native_step_available,
        stage_context,
    )

    def generate():
        return _generate(
            model_ref,
            input,
            config=config,
            api_key=api_key,
            max_tokens=max_tokens,
            component=component,
            extra_body=extra_body,
            on_usage=on_usage,
        )

    def run():
        return asyncio.run(generate())

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    scope = stage_context.get()
    if scope is not None and scope.owner_task is not None and native_step_available():
        owner_loop = scope.owner_task.get_loop()
        if owner_loop is not current_loop and owner_loop.is_running():
            # DBOS attaches its shared thread pool to the loop executing a Step.
            # Closing a temporary asyncio.run loop would shut down that pool.
            return asyncio.run_coroutine_threadsafe(generate(), owner_loop).result()
    if current_loop is None:
        return run()
    # Run the coroutine on a worker thread's event loop when this thread already has one.
    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(copy_context().run, run).result()
