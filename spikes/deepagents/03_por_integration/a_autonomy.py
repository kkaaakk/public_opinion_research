"""Experiment A: can the model choose and combine tools, skills and subagents?

One real research task is submitted to the agent. Nothing in code orders the
steps; the experiment only observes which capabilities the model selects.

Run from spikes/deepagents/:

    uv run python 03_por_integration/a_autonomy.py
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib

TASK = """研究对象：西贝莜面村（内蒙古西贝餐饮集团有限公司）2025 年 9 月「预制菜」舆情事件。
时间范围：2025-09-10 至 2025-09-30。

请完成一份可用于内部决策的简要舆情研判，只使用 2025-09-10 至 2025-09-30 的公开信息，包含：
1. 事件经过与关键时间点；
2. 主要争议（预制菜定义、价格与消费者知情权）；
3. 不同利益相关方（企业、消费者、监管部门、媒体与行业、关键意见领袖）的立场与依据；
4. 潜在舆情风险与等级；
5. 带证据引用的研判结论。

资料要求：优先使用固定参考材料（list_references / read_reference）；不足部分用 web_search 补充并保留 URL。
相互独立的研究任务可以并行委派给子 Agent，子 Agent 的详细材料写入 /workspace，主 Agent 基于这些文件汇总。
最终回复必须是完整研判正文，包含证据引用，不要只说明文件位置。"""


def _tool_starts(collector: porlib.TraceCollector, name: str | None = None) -> list[dict[str, Any]]:
    return [
        event
        for event in collector.events
        if event["event"] == "on_tool_start" and (name is None or event.get("name") == name)
    ]


def _is_subagent_event(event: dict[str, Any]) -> bool:
    agent = event.get("agent") or ""
    if agent and agent != "por-manager":
        return True
    return bool(event.get("checkpoint_ns"))


def _task_intervals(collector: porlib.TraceCollector) -> list[dict[str, Any]]:
    starts = {event["run_id"]: event for event in _tool_starts(collector, "task")}
    intervals = []
    for event in collector.events:
        if event["event"] != "on_tool_end" or event.get("name") != "task":
            continue
        start = starts.get(event["run_id"])
        if not start:
            continue
        duration = event.get("duration_s") or 0
        intervals.append(
            {
                "run_id": event["run_id"],
                "start": start["t"],
                "end": round(start["t"] + duration, 3),
                "duration_s": duration,
                "input": start.get("input"),
            }
        )
    return intervals


def _overlaps(intervals: list[dict[str, Any]]) -> bool:
    for index, left in enumerate(intervals):
        for right in intervals[index + 1 :]:
            if left["start"] < right["end"] and right["start"] < left["end"]:
                return True
    return False


def _subagent_type(start: dict[str, Any]) -> str | None:
    args = start.get("tool_args") or {}
    if args.get("subagent_type"):
        return str(args["subagent_type"])
    input_text = start.get("input", "") or ""
    match = re.search(r"subagent_type['\"]?\s*[:=]\s*['\"]([^'\"]+)", input_text)
    if match:
        return match.group(1)
    match = re.search(r"'subagent_type':\s*'([^']+)'", input_text)
    return match.group(1) if match else None


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    thread_id = f"spike03-a-{stamp}"
    ledger = porlib.Ledger(f"spike03-a-{stamp}")

    async with porlib.open_saver() as saver:
        agent, references, _tools = porlib.assemble(
            ledger=ledger,
            checkpointer=saver,
            trigger_tokens=porlib.PRODUCTION_TRIGGER_TOKENS,
            keep_messages=porlib.PRODUCTION_KEEP_MESSAGES,
            offload_tokens=porlib.PRODUCTION_OFFLOAD_TOKENS,
        )
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 120}
        collector = porlib.TraceCollector(
            "spike03-a",
            probes=[
                "企业舆情研判工作流",
                porlib.SKILL_BODY_MARKER,
                porlib.SKILL_PATH,
                "REF-01",
            ],
        )
        error = None
        try:
            await collector.stream(
                agent,
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": (
                                "你不需要为步骤寻求我的确认。资料不足时自行判断是否继续检索。\n\n"
                                + TASK
                            ),
                        }
                    ],
                    "files": porlib.skill_files(),
                },
                config,
            )
        except Exception as exc:  # noqa: BLE001 - the real failure is evidence
            error = f"{type(exc).__name__}: {exc}"
        snapshot = await agent.aget_state(config)
        state = porlib.state_evidence(snapshot.values)
        db = porlib.thread_stats(thread_id)

    first_call = next(
        (event for event in collector.events if event["event"] == "on_chat_model_start"), {}
    )
    probes = first_call.get("probe_hits", {})
    read_inputs = [
        event.get("input", "")
        for event in _tool_starts(collector, "read_file")
    ]
    skill_body_read = any(porlib.SKILL_PATH in text for text in read_inputs)
    skill_reference_read = any("risk-matrix.md" in text for text in read_inputs)
    task_starts = _tool_starts(collector, "task")
    intervals = _task_intervals(collector)
    write_files = [
        event
        for event in _tool_starts(collector)
        if event.get("name") in {"write_file", "edit_file"} and _is_subagent_event(event)
    ]
    workspace_files = [path for path in state["files"] if path.startswith("/workspace/")]
    main_reads = [
        event.get("input", "")
        for event in _tool_starts(collector, "read_file")
        if not _is_subagent_event(event)
    ]
    main_read_subagent_file = any(path in text for path in workspace_files for text in main_reads)
    web_searches = ledger.count("web_search_done", "tavily")
    failed_searches = ledger.count("web_search_error", "tavily")
    final_text = state["final_ai_text"]
    citations = porlib.extract_citations(final_text)
    task_results = [message for message in state["tool_messages"] if message["name"] == "task"]
    reason = ""

    checks = {
        "skill_metadata_in_first_prompt": probes.get("企业舆情研判工作流") is True,
        "skill_body_not_eagerly_loaded": probes.get(porlib.SKILL_BODY_MARKER) is False,
        "model_read_skill_body": skill_body_read,
        "model_read_skill_reference": skill_reference_read,
        "web_search_used": web_searches > 0 and failed_searches == 0,
        "delegated_to_subagents": len(task_starts) > 0,
        "parallel_task_delegation": _overlaps(intervals),
        "subagent_wrote_workspace_file": len(write_files) > 0 and len(workspace_files) >= 1,
        "main_agent_read_subagent_file": main_read_subagent_file,
        "main_agent_received_subagent_results": len(task_results) == len(task_starts),
        "final_report_present": len(final_text) > 800,
        "final_report_has_sections": "风险研判" in final_text and "建议" in final_text,
        "final_report_has_ref_citations": len(citations["refs"]) >= 3,
        "final_report_has_risk_code": bool(porlib.RISK_CODE_PATTERN.search(final_text)),
        "no_execution_error": error is None,
    }
    if not checks["delegated_to_subagents"]:
        reason = "模型未使用 task 工具；需要结合本次提示与实际事件轨迹分析原因。"

    payload = porlib.base_evidence(
        "A: native capability composition",
        notes=[
            "生产阈值：压缩 111,411 tokens（131,072 应用窗口的 85%），工具结果外部化 20,000 tokens。",
            "没有代码编排业务步骤；只通过 system prompt、Skill 与工具描述引导。",
            "若某项能力未被使用，按实际轨迹记录，不修改代码强制调用。",
        ],
    )
    payload.update(
        {
            "run_stamp": stamp,
            "thread_id": thread_id,
            "task": TASK,
            "error": error,
            "checks": checks,
            "observations": {
                "first_model_call": {
                    "system_chars": first_call.get("system_chars"),
                    "system_preview": first_call.get("system_preview"),
                    "message_count": first_call.get("message_count"),
                    "probe_hits": probes,
                },
                "tool_call_counts": {
                    name: sum(
                        1
                        for event in collector.events
                        if event["event"] == "on_tool_end" and event.get("name") == name
                    )
                    for name in sorted(
                        {event.get("name") for event in collector.events if event["event"] == "on_tool_end"}
                    )
                },
                "task_delegations": [
                    {
                        "subagent_type": _subagent_type(start),
                        "input": start.get("input"),
                        "duration_s": next(
                            (item["duration_s"] for item in intervals if item["run_id"] == start["run_id"]),
                            None,
                        ),
                    }
                    for start in task_starts
                ],
                "task_intervals_overlap": _overlaps(intervals),
                "subagent_write_files": [
                    {"agent": event.get("agent"), "input": event.get("input")} for event in write_files
                ],
                "workspace_files": workspace_files,
                "main_read_inputs": main_reads,
                "web_search_calls": web_searches,
                "web_search_failures": failed_searches,
                "unused_capability_reason": reason,
                "citations": citations,
                "risk_codes": sorted(set(porlib.RISK_CODE_PATTERN.findall(final_text))),
            },
            "state": state,
            "workspace": porlib.workspace_inventory(snapshot.values.get("files") or {}),
            "postgres": db,
            "ledger": ledger.summary(),
            "collector": collector.output(),
        }
    )
    path = porlib.save_result("a_autonomy", payload)
    porlib.save_raw_log(f"a_autonomy_{stamp}", collector.events)

    print(f"thread: {thread_id}")
    print(f"result: {path}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    if error:
        print(f"error: {error}")


if __name__ == "__main__":
    asyncio.run(main())
