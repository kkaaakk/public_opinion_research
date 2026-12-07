"""Summarize complete SDK turns into structured research progress."""

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from open_deep_research.llm.generation import generate_structured
from open_deep_research.web.run_data import dumps

NonemptyText = Annotated[str, Field(min_length=1)]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    content: NonemptyText
    evidence_refs: list[str]


class ResearchProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    findings: list[Finding]
    completed_tasks: list[NonemptyText]
    evidence_gaps: list[NonemptyText]
    next_steps: list[NonemptyText]


async def summarize_history(
    compactable_text: str,
    *,
    previous_progress: dict[str, Any] | None,
    task_context: str,
    model_name: str,
    config: Mapping[str, Any] | None = None,
    max_tokens: int | None = None,
) -> ResearchProgress:
    """Merge one history batch with prior research progress in one model call."""
    prompt = (
        "Update the research progress for the original task using the prior progress and "
        "newly covered history as research records. Retain concise, relevant findings. "
        "Merge duplicates and correct findings superseded by later evidence. "
        "Distinguish confirmed facts from analysis in each finding. Use evidence_refs "
        "for the exact existing references that support it. Report unsupported questions "
        "as evidence gaps. Record completed work to avoid repeating it. "
        "Suggest possible next steps as guidance for the Agent's own decisions. "
        "Preserve key dates, figures and conflicting evidence when they matter to the task.\n\n"
        f"Original task:\n{task_context}\n\n"
        f"Prior research progress:\n{dumps(previous_progress)}\n\n"
        f"Newly covered history:\n{compactable_text}"
    )
    progress = await generate_structured(
        model_name, prompt, ResearchProgress, config=config,
        max_tokens=max_tokens, component="rolling_compact",
    )
    if not any((progress.findings, progress.completed_tasks, progress.evidence_gaps, progress.next_steps)):
        raise ValueError("Compaction returned empty research progress")
    return progress
