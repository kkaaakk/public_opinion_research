"""Bounded access to the current Run's committed research artifacts."""

from typing import Annotated, Literal

from agents.tool_context import ToolContext
from pydantic import Field

from open_deep_research.runtime.sdk_context import AgentContext
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.tools import business_tool
from open_deep_research.web.run_data import dumps

RESULT_PAGE_CHARS = 12_000
Offset = Annotated[int, Field(ge=0)]
Reference = Annotated[str, Field(min_length=1, max_length=90)]


def page(content: str, offset: int, limit: int) -> dict:
    end = min(offset + limit, len(content))
    return {
        "offset": offset,
        "next_offset": end if end < len(content) else None,
        "total_chars": len(content),
        "content": content[offset:end],
    }


@business_tool(
    domain="core",
    effect="read",
    internal=True,
    description_override=(
        "Read a committed result by ID in this Run. Use section=markdown for the report "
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
    entry = harness.artifacts.get(result_id)
    if entry is None or not (
        harness.role in {"manager", "report_agent"}
        or entry[0] == harness.role
        or (harness.role == "internal_knowledge" and entry[0] == "public_signal")
    ):
        raise _ToolRejected("Result is unavailable for this Run and role.")
    _, artifact = entry
    if section == "markdown":
        content = artifact["markdown"] if "markdown" in artifact else artifact["result"]["report"]
    else:
        content = dumps(artifact)
    if offset > len(content):
        raise _ToolRejected("Offset exceeds this result's length.")
    return {"result_id": result_id, "section": section, **page(content, offset, RESULT_PAGE_CHARS)}
