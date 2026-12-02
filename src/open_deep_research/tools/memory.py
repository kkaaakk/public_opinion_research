"""Bounded access to authorized originals and specialist results in one Run."""

from typing import Annotated, Literal

from agents.tool_context import ToolContext
from pydantic import Field

from open_deep_research.runtime.agent_memory import load_memory, tool_result_reference
from open_deep_research.runtime.sdk_context import AgentContext
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.tools import business_tool
from open_deep_research.web.run_data import dumps

RESULT_PAGE_CHARS = 12_000
Offset = Annotated[int, Field(ge=0)]
Reference = Annotated[str, Field(min_length=1, max_length=90)]


def page(content: str, offset: int, limit: int) -> dict:
    if offset > len(content):
        raise _ToolRejected("Offset exceeds this result's length.")
    end = min(offset + limit, len(content))
    return {
        "offset": offset,
        "next_offset": end if end < len(content) else None,
        "total_chars": len(content),
        "content": content[offset:end],
    }


def _can_read(reader: str, producer: str) -> bool:
    return (
        reader == "manager"
        or reader == producer
        or (reader == "report_agent" and producer in {"public_signal", "internal_knowledge"})
        or (reader == "internal_knowledge" and producer == "public_signal")
    )


@business_tool(
    domain="core",
    internal=True,
    description_override=(
        "Read an accepted result by ID in this Run. Use section=markdown for the report "
        "or evidence body. Offsets count characters. Continue at next_offset."
    ),
)
async def get_research_result(
    context: ToolContext[AgentContext],
    result_id: Reference,
    section: Literal["full", "markdown"] = "full",
    offset: Offset = 0,
) -> dict:
    harness = context.context.harness
    entry = harness.accepted_artifacts.get(result_id)
    unavailable = "Result is unavailable for this Run and role."
    if harness.run_id is None or entry is None or not _can_read(harness.role, entry[0]):
        raise _ToolRejected(unavailable)
    artifact = await load_memory(harness.run_id, entry[0], result_id)
    if artifact is None or artifact["id"] != result_id:
        raise _ToolRejected(unavailable)
    if section == "markdown":
        content = artifact["markdown"] if "markdown" in artifact else artifact["result"]["report"]
    else:
        content = dumps(artifact)
    return {
        "result_id": result_id,
        "section": section,
        **page(content, offset, RESULT_PAGE_CHARS),
    }


@business_tool(
    domain="core",
    internal=True,
    description_override=(
        "Read an original tool result from this assignment or accepted evidence "
        "by result_ref and character offset. Continue at next_offset."
    ),
)
async def get_tool_result(
    context: ToolContext[AgentContext],
    result_ref: Reference,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=RESULT_PAGE_CHARS)] = 6000,
) -> dict:
    harness = context.context.harness
    unavailable = "Tool result is unavailable for this Run and role."
    if harness.run_id is None or not result_ref.startswith("TOOL_"):
        raise _ToolRejected(unavailable)
    own_call = next((
        call for call in harness.results.values()
        if call.status == "succeeded" and call.result_ref == result_ref
    ), None)
    producer = harness.role if own_call else next((
        role for role, refs in harness.accepted_artifacts.values()
        if result_ref in refs and _can_read(harness.role, role)
    ), None)
    if producer is None:
        raise _ToolRejected(unavailable)
    stored = await load_memory(harness.run_id, producer, result_ref)
    if (
        stored is None
        or tool_result_reference(harness.run_id, producer, stored) != result_ref
        or (own_call and stored["invocation_id"] != harness.sdk_run_id)
    ):
        raise _ToolRejected(unavailable)
    return {
        "result_ref": result_ref,
        "tool_name": stored["tool_name"],
        "call_id": stored["call_id"],
        **page(stored["output"], offset, limit),
    }
