"""Deterministic scripted chat model for durable-execution experiments.

The model never calls a provider. A responder receives the full message list and
returns the next `AIMessage`, which makes each run reproducible while still
exercising LangChain/LangGraph message, tool-call and usage plumbing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from common.ledger import Ledger

Responder = Callable[[list[BaseMessage]], AIMessage]


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content
        )
    return str(content)


def _call_id(messages: Sequence[BaseMessage], name: str, index: int) -> str:
    digest = hashlib.sha1(
        f"{len(messages)}:{name}:{index}".encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:8]
    return f"call_{digest}_{index}"


def ai_message(
    text: str = "",
    tool_calls: Sequence[dict[str, Any]] = (),
    *,
    usage: dict[str, int] | None = None,
) -> AIMessage:
    """Build a deterministic AIMessage with optional tool calls and usage."""

    calls = []
    for index, spec in enumerate(tool_calls):
        calls.append(
            {
                "name": spec["name"],
                "args": spec.get("args") or {},
                "id": spec.get("id") or f"call_fixed_{index}",
                "type": "tool_call",
            }
        )
    kwargs: dict[str, Any] = {}
    if usage:
        kwargs["usage_metadata"] = usage
    return AIMessage(content=text, tool_calls=calls, **kwargs)


def last_tool_message(messages: Sequence[BaseMessage]) -> ToolMessage | None:
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            return message
    return None


def tool_message_names(messages: Sequence[BaseMessage]) -> list[str]:
    return [message.name or "" for message in messages if isinstance(message, ToolMessage)]


def is_summary_request(messages: Sequence[BaseMessage]) -> bool:
    """Detect the SummarizationMiddleware prompt in the locked version."""

    for message in messages:
        if "Context Extraction Assistant" in _text_of(message.content):
            return True
    return False


class ScriptedChatModel(BaseChatModel):
    """A BaseChatModel that returns scripted responses and records each attempt."""

    model_name: str = "spike-scripted"
    responder: Responder
    ledger: Ledger | None = None
    ledger_name: str = "model"

    @property
    def _llm_type(self) -> str:
        return "spike-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        # Tool binding does not change the scripted responses; create_agent only
        # needs a runnable that accepts the bound tool list.
        return self

    def _respond(self, messages: list[BaseMessage]) -> AIMessage:
        if self.ledger is not None:
            self.ledger.record(
                "model_call",
                self.ledger_name,
                {
                    "message_count": len(messages),
                    "last_type": type(messages[-1]).__name__ if messages else None,
                    "last_name": getattr(messages[-1], "name", None) if messages else None,
                    "summary_request": is_summary_request(messages),
                },
            )
        response = self.responder(messages)
        if response.usage_metadata is None:
            input_chars = sum(len(_text_of(message.content)) for message in messages)
            output_chars = len(_text_of(response.content))
            input_tokens = max(1, input_chars // 4)
            output_tokens = max(1, output_chars // 4 + 12 * len(response.tool_calls))
            response.usage_metadata = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            }
        return response

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._respond(messages))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def describe_messages(messages: Sequence[BaseMessage], limit: int = 6) -> list[dict[str, Any]]:
    """Compact message digest used inside scripted responses and evidence."""

    digest: list[dict[str, Any]] = []
    for message in list(messages)[-limit:]:
        item = {
            "type": type(message).__name__,
            "name": getattr(message, "name", None),
            "chars": len(_text_of(message.content)),
            "preview": _text_of(message.content)[:180],
        }
        if isinstance(message, ToolMessage):
            item["tool_call_id"] = message.tool_call_id
            item["status"] = message.status
        digest.append(item)
    return digest


def dump_usage(usage: dict[str, Any] | None) -> str:
    return json.dumps(usage or {}, ensure_ascii=False, default=str)
