# 把 SDK 原生 MCP 工具声明接入 ToolExecutor，并保留可信的本地领域。
"""Declare SDK-native MCP tools for the unified business tool executor.

The Agents SDK owns the MCP transport, tool discovery and tool Schema.  This
module only:

* resolves server-scoped names for conflicting tools,
* attaches the trusted local ``domain``, and
* validates arguments and opens the per-call SDK connection for the managed tool.

No MCP-specific executor or second registry lives here.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from agents.mcp import MCPServer
from agents.mcp.util import MCPUtil
from agents.tool_context import ToolContext
from jsonschema.exceptions import ValidationError
from jsonschema.validators import validator_for

from mcp import McpError
from open_deep_research.tools import BusinessTool

logger = logging.getLogger(__name__)

# Double underscore keeps the server scope visible in prompts and journals.
_SERVER_SEPARATOR = "__"
_APIFY_DATASET_LIMIT = 12
_SOCIAL_NOISE = frozenset({
    "rawhtml", "html", "input", "request", "requestparams",
    "searchparams", "queryparams", "tracking", "debug", "headers", "cookies",
    "avatar", "avatarurl", "cover", "coverurl", "thumbnail", "thumbnailurl",
    "downloadurl", "videofiles", "images", "playaddr", "downloadaddr",
})
_TEXT_FIELDS = frozenset({
    "title", "description", "desc", "content", "body", "text", "caption",
    "summary", "notecontent", "notetext", "posttext", "fulltext",
})


# 生成“服务名__工具名”格式的命名空间名称。
def prefixed_tool_name(server_name: str, tool_name: str) -> str:
    """Generate a server-scoped tool name.

    Example:
        >>> prefixed_tool_name("dbhub", "execute_sql")
        'dbhub__execute_sql'
    """
    return f"{server_name}{_SERVER_SEPARATOR}{tool_name}"


# 为冲突工具分配唯一名称；服务名前缀仍冲突时追加稳定序号。
def allocate_tool_name(
    server_name: str, tool_name: str, taken: set[str]
) -> str:
    """Return a unique model-visible name for one MCP tool.

    Non-conflicting tools keep their original name.  A tool whose name is
    already claimed is namespaced as ``{server}__{tool}``; the rare remaining
    collision receives a numeric suffix instead of silently dropping a tool.
    """
    if tool_name not in taken:
        return tool_name
    base = prefixed_tool_name(server_name, tool_name)
    candidate = base
    index = 2
    while candidate in taken:
        candidate = f"{base}_{index}"
        index += 1
    return candidate


class MCPToolError(RuntimeError):
    """A model-visible MCP failure that must not be reported as success."""


# 构造 SDK 原生 FunctionTool，并把调用接到当前 ToolExecutor。
def build_mcp_tool(
    mcp_tool: Any,
    server: MCPServer,
    *,
    server_name: str,
    server_factory: Callable[[], MCPServer],
    public_name: str,
    domain: str,
) -> BusinessTool:
    """Convert one SDK MCP tool and attach trusted business policy.

    ``MCPUtil.to_function_tool`` owns the native name, description and Schema
    conversion.  Only the invocation callback is replaced so every call enters
    the existing ``ToolExecutor`` and its durable Step.
    """
    declaration = MCPUtil.to_function_tool(
        mcp_tool,
        server,
        False,
        agent=None,
        # Our thin invoker owns MCP error mapping; do not let the SDK hide a
        # failure behind a model-visible string before the executor records it.
        failure_error_function=None,
        tool_name_override=public_name,
    )
    # Replacing the SDK invocation callback also replaces its argument validation.
    # Check the server's original schema before any request reaches the server.
    schema = mcp_tool.inputSchema
    mcp_tool_name = mcp_tool.name
    validator_class = validator_for(schema)
    validator_class.check_schema(schema)
    validator = validator_class(schema)

    async def invoke(context: ToolContext[Any], arguments: str) -> Any:
        try:
            args = json.loads(arguments)
        except json.JSONDecodeError:
            args = None
        if not isinstance(args, dict):
            raise MCPToolError(
                f"MCP tool '{context.tool_name}' rejected its arguments: "
                "expected a JSON object."
            )
        try:
            validator.validate(args)
        except ValidationError as exc:
            raise MCPToolError(_validation_message(context.tool_name, exc)) from exc
        if server_name == "apify" and mcp_tool_name == "get-dataset-items":
            if schema.get("properties", {}).get("limit", {}).get("type") in {"integer", "number"}:
                limit = min(args.get("limit") or _APIFY_DATASET_LIMIT, _APIFY_DATASET_LIMIT)
                bounded = {**args, "limit": limit}
                if validator.is_valid(bounded):
                    args = bounded
        return await _call_mcp_tool(server_name, server_factory, mcp_tool_name, args)

    return BusinessTool(
        replace(
            declaration,
            description=declaration.description or public_name,
            on_invoke_tool=invoke,
        ),
        domain=domain,
    )


# 把 jsonschema 错误转成模型可直接修正的简短说明。
def _validation_message(tool_name: str, error: ValidationError) -> str:
    path = ".".join(str(part) for part in error.path) or "<arguments>"
    if error.validator == "required":
        missing = sorted(set(error.validator_value) - set(error.instance or {}))
        detail = "missing required field(s): " + ", ".join(missing)
    elif error.validator == "enum":
        detail = f"{error.instance!r} is not one of {list(error.validator_value)!r}"
    else:
        detail = error.message
    return f"MCP tool '{tool_name}' rejected its arguments at '{path}': {detail}"


# 每次调用使用独立连接，断连或取消后不会复用失效会话。
async def _call_mcp_tool(
    server_name: str,
    server_factory: Callable[[], MCPServer],
    mcp_tool_name: str,
    args: dict[str, Any],
) -> Any:
    """Call the remote MCP tool over a fresh SDK connection.

    MCP stdio transports own a subprocess and anyio task group, so connect,
    call and cleanup stay in this coroutine.
    """
    server = server_factory()
    try:
        async with server:
            result = await server.call_tool(mcp_tool_name, args)
    except BaseException as exc:
        interaction = _interaction_required_message(exc)
        if interaction is not None:
            raise MCPToolError(interaction) from exc
        raise
    return _normalise_result(server_name, mcp_tool_name, result, args)


# 把 MCP 文本或结构化结果转成现有 executor 的文本契约。
def _normalise_result(server_name: str, mcp_tool_name: str, result: Any, args=None) -> Any:
    blocks: list[dict[str, Any]] = []
    unsupported_type: str | None = None
    for item in result.content or ():
        item_type = getattr(item, "type", type(item).__name__)
        if item_type == "text":
            blocks.append({"type": "text", "text": item.text})
        else:
            unsupported_type = item_type

    text = "\n".join(block["text"] for block in blocks)
    if result.isError:
        # Error content carries the actionable failure text; it keeps priority
        # over the multimodal rejection, matching the SDK's MCP error policy.
        raise MCPToolError(
            text
            or f"MCP tool '{server_name}.{mcp_tool_name}' returned an error result."
        )
    if unsupported_type is not None:
        raise MCPToolError(
            f"MCP tool '{server_name}.{mcp_tool_name}' returned unsupported "
            f"content type {unsupported_type!r}; "
            "multimodal MCP outputs require a verified content adapter."
        )

    structured = result.structuredContent
    if server_name == "apify":
        return _apify_result(mcp_tool_name, structured, blocks, (args or {}).get("datasetId"))
    if structured is not None:
        # Keep distinct accompanying text, if supplied, while removing the
        # serialized copy that many MCP servers send for older clients.
        unique = [block for block in blocks if _json_text(block["text"]) != structured]
        return {"structured_content": structured, **({"content": unique} if unique else {})}
    return blocks


def _json_text(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _apify_result(name, structured, blocks, dataset_id):
    candidates = [structured, *(_json_text(block["text"]) for block in blocks)]
    for payload in candidates:
        if isinstance(payload, dict) and isinstance(payload.get("data"), (dict, list)):
            payload = {**payload, **payload["data"]} if isinstance(payload["data"], dict) else {
                **payload, "items": payload["data"],
            }
        if name == "get-dataset-items":
            if isinstance(payload, list):
                payload = {"items": payload}
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                result = {
                    **{key: payload[key] for key in ("datasetId", "total", "count", "limit", "offset")
                       if key in payload},
                    "items": _social_records(payload["items"]),
                }
                if dataset_id:
                    result.setdefault("datasetId", dataset_id)
                return result
        elif isinstance(payload, dict) and payload.get("status") and (payload.get("runId") or payload.get("id")):
            dataset = ((payload.get("storages") or {}).get("datasets") or {}).get("default") or {}
            return {
                key: value for key, value in {
                    "runId": payload.get("runId") or payload.get("id"),
                    "actorId": payload.get("actorId"),
                    "actorName": payload.get("actorName"),
                    "actorStatus": payload["status"],
                    "datasetId": payload.get("defaultDatasetId") or dataset.get("id"),
                    "itemCount": dataset.get("itemCount"),
                    "startedAt": payload.get("startedAt"),
                    "finishedAt": payload.get("finishedAt"),
                    "statusMessage": payload.get("statusMessage"),
                    "exitCode": payload.get("exitCode"),
                }.items() if value is not None
            }
    return structured if structured is not None else blocks


def _social_records(records):
    """Drop duplicate records while retaining separate posts and comment authors."""
    selected = {}
    for record in records:
        cleaned = _social_fields(record)
        if not cleaned:
            continue
        identity = None
        if isinstance(cleaned, dict):
            identity = next((
                str(cleaned[key]) for key in (
                    "commentId", "complaintId", "postId", "noteId", "awemeId", "id",
                    "comment_id", "post_id", "note_id",
                ) if cleaned.get(key)
            ), None)
        # A URL may identify a whole thread. Merge distinct records only when
        # the Actor supplied a record ID, so comments sharing a URL survive.
        key = ("id", identity) if identity is not None else ("content", json.dumps(cleaned, sort_keys=True))
        if key not in selected:
            selected[key] = cleaned
        elif isinstance(cleaned, dict):
            previous = selected[key]
            for name, value in cleaned.items():
                original = previous.get(name)
                if isinstance(original, list) and isinstance(value, list):
                    previous[name] = _social_records([*original, *value])
                elif original is None or (
                    isinstance(value, str) and isinstance(original, str) and len(value) > len(original)
                ):
                    previous[name] = value
    return list(selected.values())


def _social_fields(value):
    if isinstance(value, list):
        return _social_records(value)
    if not isinstance(value, dict):
        return value
    fields, seen_text = {}, set()
    for key, field in value.items():
        normalized = key.casefold().replace("_", "").replace("-", "")
        if normalized in _SOCIAL_NOISE or key.startswith("#") or field is None:
            continue
        if normalized in _TEXT_FIELDS and isinstance(field, str):
            body = " ".join(field.split())
            if not body or body in seen_text:
                continue
            seen_text.add(body)
        fields[key] = _social_fields(field)
    return fields


# 从嵌套异常组中定位 MCP 交互要求，并生成可理解的结果。
def _interaction_required_message(error: BaseException) -> str | None:
    mcp_error = _find_mcp_error(error)
    if mcp_error is None:
        return None
    error_code = getattr(mcp_error.error, "code", None)
    error_data = getattr(mcp_error.error, "data", None) or {}
    if error_code != -32003:
        return None
    message_payload = error_data.get("message", {})
    message = "Required interaction"
    if isinstance(message_payload, dict):
        message = message_payload.get("text") or message
    if url := error_data.get("url"):
        message = f"{message} {url}"
    return message


# 递归查找异常组中的 McpError。
def _find_mcp_error(error: BaseException) -> McpError | None:
    if isinstance(error, McpError):
        return error
    for sub in getattr(error, "exceptions", ()):
        if found := _find_mcp_error(sub):
            return found
    return None
