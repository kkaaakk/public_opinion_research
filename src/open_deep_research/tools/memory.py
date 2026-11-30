"""Bounded access to the current Run's committed research artifacts."""

import re
from typing import Annotated, Literal

from agents.tool_context import ToolContext
from pydantic import BaseModel, ConfigDict, Field

from open_deep_research.budget import estimate_text_tokens
from open_deep_research.runtime.agent_memory import (
    history_reference,
    load_memory,
    save_memory,
)
from open_deep_research.runtime.sdk_context import AgentContext
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.tools import business_tool
from open_deep_research.web.run_data import digest, dumps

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
        content = (
            artifact["markdown"]
            if "markdown" in artifact
            else artifact["result"]["report"]
        )
    else:
        content = dumps(artifact)
    if offset > len(content):
        raise _ToolRejected("Offset exceeds this result's length.")
    return {
        "result_id": result_id,
        "section": section,
        **page(content, offset, RESULT_PAGE_CHARS),
    }


_RESEARCH_PROGRESS = (
    "completed_research",
    "key_findings",
    "evidence_refs",
    "contradictions",
    "uncertainties",
    "failed_attempts",
    "pending_tasks",
)
_PROGRESS_LIST_FIELDS = {
    "public_signal": _RESEARCH_PROGRESS,
    "internal_knowledge": _RESEARCH_PROGRESS,
    "manager": (
        "completed_tasks",
        "result_refs",
        "coverage_gaps",
        "review_findings",
        "decisions",
        "pending_tasks",
    ),
    "report_agent": (
        "drafted_sections",
        "evidence_refs",
        "citation_checks",
        "risk_findings",
        "response_actions",
        "open_checks",
        "revision_notes",
    ),
}
_PROGRESS_SCALAR_FIELDS = {
    "manager": {"research_goal", "candidate_report_ref"},
    "report_agent": {"report_goal"},
}


class ProgressPatch(BaseModel):
    """Replace fields, append distinct list entries, or remove fields."""

    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    set: dict[str, str | list[str]] = Field(default_factory=dict)
    append: dict[str, list[str]] = Field(default_factory=dict)
    remove: list[str] = Field(default_factory=list)


def progress_instructions(role: str) -> str:
    scalar = _PROGRESS_SCALAR_FIELDS.get(role, {"research_goal"})
    return (
        "\n\nMaintain your role's Research Progress with update_research_progress. "
        "Use the current version from the progress view or get_research_progress. "
        "Submit one patch per model turn. Use set to replace or correct a field, append "
        "to add distinct list entries, and remove to delete a field. Update after a "
        "major assignment, a key finding or contradiction, a failed direction, a "
        "change of plan, and before finishing when there is new progress to record. "
        "Keep stable evidence and artifact IDs. Record uncertainty as uncertainty. "
        "Batch related changes and keep entries short. "
        f"Text fields are {', '.join(sorted(scalar))}. "
        f"List fields are {', '.join(_PROGRESS_LIST_FIELDS[role])}."
    )


def patch_progress(role: str, current: dict, patch: ProgressPatch) -> dict:
    if patch.expected_version != current["version"]:
        raise _ToolRejected(
            f"Progress version is {current['version']}. Read it before retrying."
        )
    lists = set(_PROGRESS_LIST_FIELDS[role])
    scalars = _PROGRESS_SCALAR_FIELDS.get(role, {"research_goal"})
    fields = list(patch.set) + list(patch.append) + patch.remove
    if not fields or len(set(fields)) != len(fields) or set(fields) - (lists | scalars):
        raise _ToolRejected(
            "Use one operation for each allowed field in a nonempty progress patch."
        )
    progress = current["progress"].copy()
    for key in patch.remove:
        progress.pop(key, None)
    for key, value in patch.set.items():
        if isinstance(value, list) != (key in lists):
            raise _ToolRejected(f"Use the declared progress field type for {key}.")
        progress[key] = value
    for key, values in patch.append.items():
        if key not in lists:
            raise _ToolRejected(f"Append requires a list field, got {key}.")
        progress[key] = list(dict.fromkeys([*progress.get(key, []), *values]))
    for value in progress.values():
        entries = value if isinstance(value, list) else [value]
        if len(entries) > 16 or any(
            not entry.strip() or len(entry) > 400 for entry in entries
        ):
            raise _ToolRejected(
                "Use at most 16 nonempty entries of up to 400 characters per field."
            )
    if estimate_text_tokens(dumps(progress)) > 1600:
        raise _ToolRejected(
            "Progress exceeds 1600 tokens. Keep the current facts and references."
        )
    return progress


@business_tool(
    domain="core",
    effect="read",
    internal=True,
    description_override="Read your role's current Research Progress document and version.",
)
async def get_research_progress(context: ToolContext[AgentContext]) -> dict:
    return context.context.harness.progress


@business_tool(
    domain="core",
    effect="idempotent",
    internal=True,
    description_override=(
        "Apply one versioned patch to your role's progress. Set replaces fields, "
        "append adds unique list entries, and remove deletes fields."
    ),
)
async def update_research_progress(
    context: ToolContext[AgentContext], patch: ProgressPatch
) -> dict:
    harness = context.context.harness
    if harness.run_id is None:
        raise _ToolRejected("Research Progress requires an owning Run.")
    if (
        harness.first_tool_calls.get(context.tool_name, context.tool_call_id)
        != context.tool_call_id
    ):
        raise _ToolRejected("Submit one progress patch per model turn.")
    prior = harness.progress
    updated = patch_progress(harness.role, prior, patch)
    if updated == prior["progress"]:
        return prior
    # The parent Step and turn survive child Runner re-entry. Provider-generated
    # inner call IDs need not. The base ref fences changes after a divergent retry.
    ref = "PROGRESS_" + digest(
        (
            harness.task_id,
            harness.model_turn,
            prior.get("progress_ref"),
            patch.model_dump(mode="json"),
        )
    )
    checkpoint = {
        "version": prior["version"] + 1,
        "progress": updated,
        "progress_ref": ref,
    }
    await save_memory(harness.run_id, harness.role, ref, checkpoint)
    return checkpoint


@business_tool(
    domain="core",
    effect="read",
    internal=True,
    description_override=(
        "Inspect your role's original Session and active Runner history. Supply a position "
        "or keyword for previews, or message_ref and offset for the original message."
    ),
)
async def get_history(
    context: ToolContext[AgentContext],
    start: Offset = 0,
    keyword: Annotated[str | None, Field(max_length=180)] = None,
    message_ref: Reference | None = None,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=12)] = 6,
) -> dict:
    harness = context.context.harness
    items = [*harness.raw_history, *harness.latest_response]
    if message_ref:
        for index, item in enumerate(items):
            if message_ref == history_reference(index, item):
                content = dumps(item)
                if offset > len(content):
                    raise _ToolRejected("Offset exceeds this message's length.")
                return {
                    "message_ref": message_ref,
                    "position": index,
                    **page(content, offset, 6000),
                }
        raise _ToolRejected("Message is unavailable for this Run and role.")

    entries = []
    candidate_refs = {}
    tool_calls = {}
    next_start = None
    pattern = re.compile(re.escape(keyword), re.IGNORECASE) if keyword else None
    folded = keyword.casefold() if keyword else None
    for index, item in enumerate(items):
        kind = item.get("type") or "message"
        if kind == "function_call":
            tool_calls[item["call_id"]] = item
        if index < start:
            continue
        content = dumps(item)
        match = pattern.search(content) if pattern else None
        if folded and match is None and folded not in content.casefold():
            continue
        if len(entries) == limit:
            next_start = index
            break
        preview_start = max(0, match.start() - 120) if match else 0
        entry = {
            "position": index,
            "message_ref": history_reference(index, item),
            "type": item.get("type", item.get("role")),
            "preview": content[preview_start:preview_start + 480],
        }
        entries.append(entry)
        if kind == "function_call_output" and (call := tool_calls.get(item["call_id"])):
            entry["tool_name"] = call["name"]
            output = item["output"]
            if isinstance(output, str):
                if pattern and (output_match := pattern.search(output)):
                    entry["output_match_offset"] = output_match.start()
                if len(output) >= 2400:
                    ref = "TOOL_" + digest((call, output))
                    candidate_refs.setdefault(ref, []).append(entry)
    if candidate_refs and harness.run_id is not None:
        stored = await load_memory(harness.run_id, harness.role, list(candidate_refs), refs_only=True)
        for ref in stored:
            for entry in candidate_refs[ref]:
                entry["result_ref"] = ref
    return {"entries": entries, "next_start": next_start, "total_messages": len(items)}


@business_tool(
    domain="core",
    effect="read",
    internal=True,
    description_override="Read an offloaded tool output in this role by result_ref and character offset.",
)
async def get_tool_result(
    context: ToolContext[AgentContext],
    result_ref: Reference,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=RESULT_PAGE_CHARS)] = 6000,
) -> dict:
    harness = context.context.harness
    if harness.run_id is None or not result_ref.startswith("TOOL_"):
        raise _ToolRejected("Tool result is unavailable for this Run and role.")
    stored = (await load_memory(harness.run_id, harness.role, [result_ref])).get(
        result_ref
    )
    if stored is None:
        raise _ToolRejected("Tool result is unavailable for this Run and role.")
    output = stored["output"]
    # A row can outlive an attempt that never published its Session. Require
    # the exact call and result in the SDK's active or inherited raw history.
    call = None
    for item in harness.raw_history:
        if item.get("call_id") != stored["call_id"]:
            continue
        if item["type"] == "function_call":
            call = item
        elif item["type"] == "function_call_output":
            if call is not None and item["output"] == output and result_ref == "TOOL_" + digest((call, output)):
                break
            call = None
    else:
        raise _ToolRejected("Tool result is unavailable for this Run and role.")
    if offset > len(output):
        raise _ToolRejected("Offset exceeds this result's length.")
    return {
        "result_ref": result_ref,
        "tool_name": stored["tool_name"],
        "call_id": stored["call_id"],
        **page(output, offset, limit),
    }
