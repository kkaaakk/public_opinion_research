"""Business declarations for official SDK FunctionTool implementations.

The SDK owns tool declarations: ``@function_tool`` produces the model-visible
name, description, JSON Schema, argument validation and defaults. This module
adds the domain and cancellation policy used by ``ToolManager`` and
``ToolExecutor``.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from inspect import iscoroutinefunction, signature
from typing import Any, get_origin, get_type_hints

from agents import FunctionTool, function_tool
from agents.tool_context import ToolContext


@dataclass(frozen=True)
class BusinessTool:
    """An official SDK tool plus the business metadata kept outside it."""

    sdk_tool: FunctionTool
    domain: str
    drain_on_cancel: bool = False
    internal: bool = False

    @property
    def name(self) -> str:
        return self.sdk_tool.name

    @property
    def description(self) -> str:
        return self.sdk_tool.description


def register_tool(
    tool: FunctionTool,
    *,
    domain: str,
    drain_on_cancel: bool = False,
    internal: bool = False,
) -> BusinessTool:
    """Pair an SDK declaration with its domain and cancel policy.

    ``drain_on_cancel`` marks tools whose business callable is synchronous: a
    cancelled SDK call must still wait for that thread.
    """
    # Match the catalog stored by existing por.manager_catalog steps.
    tool.params_json_schema.update(title=tool.name, description=tool.description)
    return BusinessTool(tool, domain, drain_on_cancel=drain_on_cancel, internal=internal)


def business_tool(
    *,
    domain: str,
    drain_on_cancel: bool = False,
    internal: bool = False,
    **sdk_options: Any,
) -> Callable[[Callable[..., Any]], BusinessTool]:
    """Declare one SDK tool whose body runs inside the shared ToolExecutor.

    The decorated function must take ``ToolContext`` first; the remaining
    parameters keep the official SDK name, description, JSON Schema,
    validation and defaults. ``ToolManager`` binds the declaration to the
    invocation's executor. The SDK runs synchronous functions in a thread,
    which the executor waits for on cancellation.
    """
    options = {
        "use_docstring_info": False,
        "strict_mode": False,
        "failure_error_function": None,
        **sdk_options,
    }

    def declare(function: Callable[..., Any]) -> BusinessTool:
        parameters = list(signature(function).parameters.values())
        annotations = get_type_hints(function, include_extras=True)
        first_parameter = parameters[0] if parameters else None
        context_annotation = (
            annotations.get(first_parameter.name) if first_parameter else None
        )
        if (get_origin(context_annotation) or context_annotation) is not ToolContext:
            raise TypeError(
                f"business_tool {function.__name__} must take ToolContext as "
                "its first parameter."
            )

        return register_tool(
            function_tool(function, **options),
            domain=domain,
            drain_on_cancel=drain_on_cancel or not iscoroutinefunction(function),
            internal=internal,
        )

    return declare


def tool_result_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(
        isinstance(block, dict) and block.get("type") == "text" for block in value
    ):
        return "\n".join(str(block.get("text", "")) for block in value)
    return json.dumps(value, ensure_ascii=False, default=str)
