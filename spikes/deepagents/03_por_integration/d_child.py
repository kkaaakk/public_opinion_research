"""Child process for Experiment D.

One child runs one agent phase against PostgreSQL and exits. The parent kills it
at the controlled slow-tool boundary, then starts a second child on the same
thread. Every model/tool event is also flushed to a trace file so the parent can
count what happened before the process died.

Run from spikes/deepagents/:

    uv run python 03_por_integration/d_recovery.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib
from langchain_core.messages import AIMessage, ToolMessage

TASK = """研究对象：西贝莜面村 2025 年 9 月「预制菜」舆情事件；时间范围 2025-09-10 至 2025-09-30。

请按下面的研究分工完成任务（这是一个受控的故障恢复实验，请严格按要求执行）：
1. 并行委派两个子 Agent：
   - evidence-researcher：补充 2025-09-15 至 2025-09-30 的公开报道证据，写入 /workspace/evidence-web.md；
   - stakeholder-analyst：基于固定参考材料分析五方立场，写入 /workspace/stakeholder.md。
2. 两个子 Agent 都返回后，必须调用 slow_evidence_scan(topic="西贝预制菜 2025-09-30 前补充扫描") 做最后一次补充扫描。
3. 读取 /workspace 中的研究文件，输出完整研判正文（含风险等级与证据引用）。

只使用 2025-09-10 至 2025-09-30 的公开信息。最终回复必须是完整研判正文，不要只说明文件位置。"""


def _write_result(payload: dict[str, Any]) -> None:
    path = Path(os.environ["SPIKE_CHILD_RESULT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _state_payload(snapshot: Any) -> dict[str, Any]:
    values = snapshot.values or {}
    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    return {
        "message_count": len(messages),
        "messages": [
            {
                "type": type(message).__name__,
                "name": getattr(message, "name", None),
                "chars": len(str(message.content)),
                "preview": str(message.content)[:280],
            }
            for message in messages[-16:]
        ],
        "tool_messages": [
            {
                "name": message.name,
                "tool_call_id": getattr(message, "tool_call_id", None),
                "chars": len(str(message.content)),
                "preview": str(message.content)[:280],
            }
            for message in messages
            if isinstance(message, ToolMessage)
        ],
        "files": {
            path: {
                "chars": len(str((data or {}).get("content", ""))),
                "preview": str((data or {}).get("content", ""))[:280],
            }
            for path, data in files.items()
        },
        "final_ai_text": next(
            (
                str(message.content)
                for message in reversed(messages)
                if isinstance(message, AIMessage) and str(message.content).strip()
            ),
            "",
        ),
        "next": list(snapshot.next or ()),
        "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id"),
    }


async def main() -> None:
    phase = os.getenv("SPIKE_PHASE", "initial")
    thread_id = os.environ["SPIKE_THREAD"]
    experiment = os.environ["SPIKE_EXPERIMENT"]
    trace_path = Path(os.environ["SPIKE_TRACE"]) if os.getenv("SPIKE_TRACE") else None
    ledger = porlib.Ledger(experiment)
    error = None
    state: dict[str, Any] = {}

    async with porlib.open_saver() as saver:
        agent, _references, _tools = porlib.assemble(
            ledger=ledger,
            checkpointer=saver,
            trigger_tokens=porlib.PRODUCTION_TRIGGER_TOKENS,
            keep_messages=porlib.PRODUCTION_KEEP_MESSAGES,
            offload_tokens=porlib.PRODUCTION_OFFLOAD_TOKENS,
            include_slow_scan=True,
        )
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 120}
        collector = porlib.TraceCollector(f"spike03-d-{phase}", sink=trace_path)
        payload = (
            {"messages": [{"role": "user", "content": TASK}], "files": porlib.skill_files()}
            if phase == "initial"
            else None
        )
        try:
            await collector.stream(agent, payload, config)
        except Exception as exc:  # noqa: BLE001 - the real error is evidence
            error = f"{type(exc).__name__}: {exc}"
        snapshot = await agent.aget_state(config)
        state = _state_payload(snapshot)

    _write_result(
        {
            "phase": phase,
            "thread_id": thread_id,
            "pid": os.getpid(),
            "error": error,
            "state": state,
            "collector_duration_s": collector.duration_s,
            "usage": collector.usage_summary(),
        }
    )


if __name__ == "__main__":
    asyncio.run(main())
