"""Bounded access to authorized originals and specialist results in one Run."""

from typing import Annotated, Literal

from agents.tool_context import ToolContext
from pydantic import Field

from open_deep_research.runtime.agent_memory import (
    load_memory,
    page,
    research_result_reference,
    tool_result_reference,
)
from open_deep_research.runtime.sdk_context import AgentContext
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.tools import business_tool
from open_deep_research.web.run_data import dumps

RESULT_PAGE_CHARS = 12_000
Offset = Annotated[int, Field(ge=0)]
Reference = Annotated[str, Field(min_length=1, max_length=90)]


def _requested_page(content: str, offset: int, limit: int) -> dict:
    if offset > len(content):
        raise _ToolRejected("Offset exceeds this result's length.")
    return page(content, offset, limit)


@business_tool(
    domain="core",
    internal=True,
    description_override=(
        "Read an accepted research result by ID in this Run. Use section=markdown "
        "for the evidence body. Offsets count characters. Continue at next_offset."
    ),
)
async def get_research_result(
    context: ToolContext[AgentContext],
    result_id: Reference,
    section: Literal["full", "markdown"] = "full",
    offset: Offset = 0,
) -> dict:
    harness = context.context.harness
    unavailable = "Result is unavailable for this Run and role."
    if harness.run_id is None or not result_id.startswith("RESEARCH_"):
        raise _ToolRejected(unavailable)
    producer = harness.memory_source(result_id)
    if producer is None:
        raise _ToolRejected(unavailable)
    artifact = await load_memory(harness.run_id, producer, result_id)
    if artifact is None or research_result_reference(harness.run_id, producer, artifact) != result_id:
        raise _ToolRejected(unavailable)
    result = artifact["result"]
    refs = list(dict.fromkeys(
        ref for ref in result["evidence_refs"]
        if ref in artifact["evidence_sources"] and harness.memory_source(ref) is not None
    ))
    if section == "markdown":
        content = result["report"]
    else:
        content = dumps(dict(result, evidence_refs=refs))
    return {
        "result_id": result_id,
        "section": section,
        "evidence_refs": refs,
        "evidence_gaps": result["evidence_gaps"],
        **_requested_page(content, offset, RESULT_PAGE_CHARS),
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
    producer = harness.memory_source(result_ref)
    if producer is None:
        raise _ToolRejected(unavailable)
    stored = await load_memory(harness.run_id, producer, result_ref)
    if (
        stored is None
        or tool_result_reference(harness.run_id, producer, stored) != result_ref
    ):
        raise _ToolRejected(unavailable)
    return {
        "result_ref": result_ref,
        "tool_name": stored["tool_name"],
        "call_id": stored["call_id"],
        **_requested_page(stored["output"], offset, limit),
    }
