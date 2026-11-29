"""Reporting stage of the public-opinion workflow."""

import re

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig

from open_deep_research.budget import (
    ModelBudgetExceeded,
    append_budget_summary,
    can_spend_model_call,
    estimate_text_tokens,
    merge_budget_usage,
    remaining_input_tokens,
    remaining_output_tokens,
    truncate_text_to_token_budget,
)
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import resolve_context_capacity
from open_deep_research.llm.generation import ModelOutputError, generate_text
from open_deep_research.prompts import public_opinion_final_report_generation_prompt
from open_deep_research.state import DeepResearchState
from open_deep_research.workflow.state_utils import (
    business_context,
    coerce_research_review,
    role_reports,
    runtime_state,
    workflow_state,
)


def _validate_report(text: str) -> None:
    """Require substantive Markdown sections before a Manager report is published."""
    outside_code = re.sub(r"(?ms)^ *(```|~~~).*?^ *\1[^\n]*", "", text)
    headings = list(re.finditer(r"(?m)^#{1,6}[ \t]+\S[^\n]*$", outside_code))
    sections = sum(
        bool(outside_code[heading.end() : following.start()].strip())
        for heading, following in zip(headings, headings[1:])
    )
    if headings:
        sections += bool(outside_code[headings[-1].end() :].strip())
    if sections < 2:
        raise ModelOutputError("Final report is missing substantive Markdown sections")


async def generate_final_report(
    state: DeepResearchState,
    config: RunnableConfig,
) -> dict:
    """One bounded synthesis from the Brief, role reports and research review."""
    cfg = Configuration.from_runnable_config(config)
    usage = runtime_state(state).get("budget", {})
    if not can_spend_model_call(cfg, usage):
        raise ModelBudgetExceeded("No model budget remains for final report synthesis")
    output = cfg.final_report_model_max_tokens
    remaining = remaining_output_tokens(cfg, usage)
    if remaining is not None:
        output = min(output, remaining)
    if output <= 0:
        raise ModelBudgetExceeded("No output budget remains for final report synthesis")
    workflow = workflow_state(state)
    # Include the full Brief. Mark omissions in evidence and retain the role reports.
    base = public_opinion_final_report_generation_prompt.format(
        brief=workflow.get("brief", ""),
        organization_context=business_context(cfg),
        report_structure=cfg.report_structure,
    )
    capacity = resolve_context_capacity(
        cfg.final_report_model, cfg.context_capacity_tokens
    )
    available = capacity - output - estimate_text_tokens(base) - 512
    input_remaining = remaining_input_tokens(cfg, usage)
    if input_remaining is not None:
        available = min(available, input_remaining - estimate_text_tokens(base) - 512)
    if available < 256:
        raise ModelBudgetExceeded(
            "Insufficient context/input budget for the Brief and report evidence"
        )
    chunks = [
        f"## {role}\n{body}"
        for role, body in sorted(role_reports(state).items())
        if body
    ]
    review = coerce_research_review(workflow.get("review"))
    if review:
        chunks.append("Research Review / unresolved gaps:\n" + review.model_dump_json())
    bounded = []
    for chunk in chunks:
        value, shortened = truncate_text_to_token_budget(
            chunk, max(1, available // max(1, len(chunks)))
        )
        bounded.append(
            value
            + (
                "\n[Evidence context bounded; omitted details remain in the role reports.]"
                if shortened
                else ""
            )
        )
    prompt = base + (
        "\n\n".join(bounded)
        or "No evidence was collected. Explicitly report that the questions cannot be answered reliably."
    )
    prompt += (
        "\n\nUse Markdown headings followed by substantive content. Treat gaps "
        "and unresolved claims in Research Review as unverified. Do not describe "
        "those points as researched or confirmed."
    )
    text, delta = await generate_text(
        cfg.final_report_model,
        prompt,
        config=config,
        max_tokens=output,
        component="report_synthesis",
    )
    _validate_report(text)
    if review and not review.research_complete:
        gaps = [*review.research_gaps, *review.unresolved_claims]
        gap_lines = "\n".join(f"- {gap}" for gap in dict.fromkeys(gaps) if gap.strip())
        text += "\n\n## 未解决的证据缺口 / Unresolved evidence gaps\n"
        text += (
            gap_lines
            or "Research Review found insufficient evidence to confirm complete coverage."
        )
    content = append_budget_summary(text, cfg, merge_budget_usage(usage, delta))
    return {
        "report": {"final": content},
        "messages": [AIMessage(content=content)],
        "runtime": {"budget": delta},
    }
