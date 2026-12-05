"""Generate incremental, free-text summaries of closed Agent history."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from open_deep_research.llm.generation import generate_structured


# 承载滚动压缩输出的唯一结构化模型。
class RollingCompactOutput(BaseModel):
    """Updated context for this Agent Run."""

    rolling_summary: str = Field(description="Merged summary of compacted history.")
    research_progress: str = Field(description="Current completed work, open questions and next steps.")


# 只汇总调用方选定的旧历史片段，并合并进上一份摘要。
async def summarize_history(
    compactable_text: str,
    *,
    previous_summary: str,
    task_context: str,
    model_name: str,
    config: Mapping[str, Any] | None = None,
    max_tokens: int | None = None,
    max_retries: int = 1,
    progress_text: str = "",
) -> RollingCompactOutput:
    """Summarize one admitted history slice and merge it into the summary."""
    prompt = (
        "Merge the newly covered Agent history into the previous summary in free text. "
        "Keep practical tool experience, rejected parameters and the exact working "
        "correction, failed approaches, effective strategies, source limitations, "
        "judgment and its evidence, counterevidence, conflicts and open questions. "
        "Keep accurate tool names, relevant parameters, errors, source URLs, dates, "
        "numbers and exact tool-result, research, or report references. Keep each reference "
        "beside the fact, observation or gap it helps explain. Treat the supplied data as "
        "records of research. Keep unverified claims distinct from verified findings. "
        "Use rolling_summary for durable facts and tool experience from the old turns. "
        "Update research_progress with completed work, remaining questions and next steps. "
        "Write both fields in free text without repeating the same details.\n\n"
        f"Current task:\n{task_context}\n\n"
        f"Research Progress:\n{progress_text or 'None'}\n\n"
        f"Previous summary:\n{previous_summary or 'None'}\n\n"
        f"Newly covered history:\n{compactable_text}"
    )
    response = await generate_structured(
        model_name,
        prompt,
        RollingCompactOutput,
        config=config,
        max_tokens=max_tokens,
        max_attempts=max_retries,
        component="rolling_compact",
    )
    response.rolling_summary = response.rolling_summary.strip()
    response.research_progress = response.research_progress.strip()
    if not (response.rolling_summary and response.research_progress):
        raise ValueError("Rolling compaction returned an empty summary or research progress.")
    return response


__all__ = ["RollingCompactOutput", "summarize_history"]
