"""Freeze each producer's tool catalog and build its research instructions."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from dbos import DBOS

from open_deep_research.budget import truncate_text_to_token_budget
from open_deep_research.configuration import Configuration, business_context
from open_deep_research.mcp.domain_filter import get_tool_domain
from open_deep_research.public_opinion_agents import (
    get_public_opinion_agent_spec as get_public_opinion_agent_spec,
)
from open_deep_research.state import RunState
from open_deep_research.time_utils import get_today_str
from open_deep_research.tools import BusinessTool
from open_deep_research.tools.manager import ToolManager
from open_deep_research.tools.plugins import LOAD_SKILL_TOOL, build_skill_prompt
from open_deep_research.tools.registry import (
    build_dynamic_tool_prompt,
    has_external_research_tool,
    tool_effect,
)


def research_assignment(
    state: RunState, role: str, task: str, *, references_only: bool = False
) -> str:
    """Attach the approved Brief and bounded prior evidence for this specialist."""
    history = [
        f"{artifact.id} — {artifact.task}"
        + ("" if references_only else f"\n{artifact.result.report}")
        for artifact in reversed(tuple(state.research_results.values()))
        if artifact.role == role
    ]
    prior, bounded = truncate_text_to_token_budget("\n\n".join(history), 4096)
    if bounded:
        prior += "\n[Older or longer evidence remains in the accepted research artifacts.]"
    return (
        f"Approved Brief version {state.brief.version}:\n{state.brief.markdown}\n\n"
        f"Manager's current evidence assignment:\n{task}\n\n"
        f"Prior results from this specialist:\n{prior or 'None'}\n\n"
        "Read prior research with get_research_result and recover offloaded tool output "
        "with get_tool_result. Use get_history for original messages and tool experience. "
        "Return the Markdown report with evidence and citations, a findings list, "
        "and an evidence_gaps list. Cite only evidence available for this assignment."
    )


def _role_tool_prompt(configurable: Configuration, spec: Any, tools: list[Any]) -> str:
    allowed_domains = spec.allowed_domains
    allowed_tools = sorted({tool.name for tool in tools})
    missing_rag_guidance = (
        "\nrag_search is unavailable. Use cited upstream evidence supplied in "
        "the research context. Flag missing internal playbooks or approvals; "
        "do not invent approved company facts or response language."
        if "rag" in allowed_domains and "rag_search" not in allowed_tools
        else ""
    )
    return (
        f"{build_dynamic_tool_prompt(tools, configurable)}\n\n"
        f"Role-specific allowed domains: {', '.join(sorted(allowed_domains))}. "
        "Role-specific tool whitelist: "
        f"{', '.join(allowed_tools)}. "
        "Do not attempt to use tools outside this whitelist."
        f"{missing_rag_guidance}"
    )


# 按角色领域装配本次运行可见的工具；DBOS Step 负责其持久化与恢复校验。
def _tool_catalog(tools: Iterable[BusinessTool]) -> list[dict[str, Any]]:
    """Render the admitted declarations as the comparable ``por.manager_catalog`` catalog.

    Discovery order follows the local registry, the configured MCP servers and
    the enabled plugins, so it can legitimately differ between the original
    execution and a recovery. The catalog is the fence that proves the Run kept
    the definitions it was admitted with, so it names them in one stable order.
    """
    return [
        {
            "name": tool.name,
            "domain": get_tool_domain(tool),
            "description": tool.description,
            "schema": tool.sdk_tool.params_json_schema,
            "effect": tool_effect(tool),
            "internal": tool.internal,
        }
        for tool in sorted(tools, key=lambda tool: tool.name)
    ]


def validate_catalog(admitted, tools):
    if admitted != _tool_catalog(tools):
        raise ValueError("Role tool definitions changed during recovery")


async def discover_role_tools(config, role, spec):
    """Admit and freeze the declared catalog in its owning Workflow."""
    if DBOS.workflow_id is not None:
        tools = None

        manager = ToolManager(role, spec, config)

        async def discover():
            nonlocal tools
            tools = await manager.discover(include_memory=True)
            return _tool_catalog(tools)

        admitted = await DBOS.run_step_async(
            {"name": "por.manager_catalog", "preemptible": True}, discover
        )
        if tools is None:
            tools = await manager.discover(include_memory=True)
            validate_catalog(admitted, tools)
    else:
        tools = await ToolManager(role, spec, config).discover(include_memory=True)
    return tools


def role_system_prompt(config, configurable, role, spec, tools):
    """Build the producer prompt from its admitted capabilities."""
    if not has_external_research_tool(tools):
        required = sorted(spec.allowed_domains - {"core"})
        raise ValueError(
            f"Public Opinion agent '{role}' ({spec.display_name}) requires "
            f"tool domains: {', '.join(required)}. Missing tools — ensure RAG is "
            "enabled (rag_enabled=true) and/or web search is configured "
            "(search_api=tavily)."
        )

    return spec.format_system_prompt(
        retrieval_tool_prompt=_role_tool_prompt(configurable, spec, tools),
        mcp_prompt=configurable.mcp_prompt or "",
        date=get_today_str(config),
        organization_context=business_context(configurable),
        skill_prompt=(
            build_skill_prompt(configurable, role, spec.allowed_domains)
            if any(tool.name == LOAD_SKILL_TOOL for tool in tools)
            else ""
        ),
    )
