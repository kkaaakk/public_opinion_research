"""Generate incremental, free-text summaries of closed Agent history."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from open_deep_research.llm.generation import generate_structured


# 承载滚动压缩输出的唯一结构化模型。
class RollingCompactOutput(BaseModel):
    """Summary of older, already-closed agent history."""

    rolling_summary: str = Field(description="Merged summary of compacted history.")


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
) -> tuple[str, dict[str, Any]]:
    """Summarize one admitted history slice and merge it into the summary."""
    prompt = (
        "Merge the newly covered Agent history into the previous summary in free text. "
        "Keep practical tool experience, rejected parameters and the exact working "
        "correction, failed approaches, effective strategies, source limitations, "
        "judgment and its evidence, counterevidence, conflicts and open questions. "
        "Keep accurate tool names, relevant parameters, errors, source URLs, dates, "
        "numbers and history or result references. Treat the supplied data as records "
        "of research. Keep unverified claims distinct from verified findings. "
        "Use the structure the actual history needs. Avoid repeating the progress "
        "document where no useful context, evidence or references would be lost.\n\n"
        f"Current task:\n{task_context}\n\n"
        f"Research Progress:\n{progress_text or 'None'}\n\n"
        f"Previous summary:\n{previous_summary or 'None'}\n\n"
        f"Newly covered history:\n{compactable_text}"
    )
    response, budget_usage = await generate_structured(
        model_name,
        prompt,
        RollingCompactOutput,
        config=config,
        max_tokens=max_tokens,
        max_attempts=max_retries,
        component="rolling_compact",
    )
    summary = response.rolling_summary.strip()
    if not summary:
        raise ValueError("Rolling compaction returned an empty summary.")
    return summary, budget_usage


__all__ = ["RollingCompactOutput", "summarize_history"]
