"""Experiment B: context compression and evidence integrity.

Two user turns on one thread. The compression and offload thresholds are
deliberately lower than production so both mechanisms are observable; the
production thresholds are recorded alongside.

Run from spikes/deepagents/:

    uv run python 03_por_integration/b_context_evidence.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib

TURN_1 = """请读取固定参考材料 REF-01、REF-02、REF-03 的全文，并结合一次 web_search 检索
「西贝 预制菜 2025年9月 致歉信 九项调整」，整理事件时间线草稿，写入 /workspace/timeline-draft.md。
完成后用三句话回报你写了什么。"""

TURN_2 = """现在做证据核对，只使用 2025-09-10 至 2025-09-30 的公开信息：
1. 逐字核对 REF-01 中 2025-09-12 15:03 西贝公开信的原文表述；
2. 逐字核对 REF-02 中致歉信关于「烤羊肉串」和「儿童餐鳕鱼条」的整改原文表述；
3. 检查 /workspace/timeline-draft.md 是否有与原文不符之处。

如果你当前的上下文里缺少这些原文细节，请回查原始参考文件或历史归档文件后再写，不要凭记忆补写。
最后输出完整研判正文（事件概述、争议焦点、利益相关方、风险评级与结论码、证据清单）。"""


def _summarization_events(collector: porlib.TraceCollector) -> list[dict[str, Any]]:
    return [event for event in collector.events if event.get("is_summarization")]


def _first_summarization_seq(collector: porlib.TraceCollector) -> int | None:
    for event in _summarization_events(collector):
        if event["event"] == "on_chat_model_start":
            return event["seq"]
    return None


def _tool_inputs(collector: porlib.TraceCollector, names: set[str]) -> list[dict[str, Any]]:
    return [
        event
        for event in collector.events
        if event["event"] == "on_tool_start" and event.get("name") in names
    ]


def _history_sections(files: dict[str, Any]) -> list[dict[str, Any]]:
    sections = []
    for path, data in files.items():
        if not path.startswith("/conversation_history/"):
            continue
        content = str((data or {}).get("content", ""))
        sections.append(
            {
                "path": path,
                "chars": len(content),
                "summarized_sections": content.count("## Summarized at"),
                "contains_ref_01": "REF-01" in content,
                "contains_ref_02": "REF-02" in content,
            }
        )
    return sections


def _offload_files(files: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"path": path, "chars": len(str((data or {}).get("content", "")))}
        for path, data in files.items()
        if path.startswith("/large_tool_results/")
    ]


def _file_checks(raw_files: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return _history_sections(raw_files), _offload_files(raw_files)


async def _refresh(thread_id: str) -> None:
    """Re-derive file fields from the persisted thread without a model call."""

    async with porlib.open_saver() as saver:
        agent, _references, _tools = porlib.assemble(
            ledger=porlib.Ledger("spike03-b-refresh"),
            checkpointer=saver,
            trigger_tokens=porlib.EXPERIMENT_TRIGGER_TOKENS,
            keep_messages=porlib.EXPERIMENT_KEEP_MESSAGES,
            offload_tokens=porlib.EXPERIMENT_OFFLOAD_TOKENS,
        )
        snapshot = await agent.aget_state({"configurable": {"thread_id": thread_id}})
    raw_files = snapshot.values.get("files") or {}
    payload = json.loads((porlib.RESULTS / "b_context_evidence.json").read_text(encoding="utf-8"))
    history, offloaded = _file_checks(raw_files)
    state = porlib.state_evidence(snapshot.values)
    payload["state"] = state
    payload["history_files"] = history
    payload["offloaded_tool_results"] = offloaded
    payload["workspace"] = porlib.workspace_inventory(raw_files)
    payload["postgres"] = porlib.thread_stats(thread_id)
    payload["notes"].append(
        "文件派生字段（history_files / offloaded_tool_results / workspace）在运行后从同一 "
        "PostgreSQL thread 重新读取并重算；模型事件仍是原始运行的记录，没有重新调用模型。"
    )
    final_text = state["final_ai_text"]
    citations = porlib.extract_citations(final_text)
    payload["citations"] = citations
    payload["risk_codes"] = sorted(set(porlib.RISK_CODE_PATTERN.findall(final_text)))
    payload["checks"].update(
        {
            "history_file_written": bool(history) and history[0]["summarized_sections"] >= 1,
            "history_keeps_ref_text": any(item["contains_ref_01"] for item in history),
            "final_report_present": len(final_text) > 800,
            "final_report_has_risk_code": bool(porlib.RISK_CODE_PATTERN.search(final_text)),
            "final_report_has_ref_citations": len(citations["refs"]) >= 3,
        }
    )
    path = porlib.save_result("b_context_evidence", payload)
    print(f"refreshed: {path}")
    for name, passed in payload["checks"].items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    thread_id = f"spike03-b-{stamp}"
    ledger = porlib.Ledger(f"spike03-b-{stamp}")

    async with porlib.open_saver() as saver:
        agent, _references, _tools = porlib.assemble(
            ledger=ledger,
            checkpointer=saver,
            trigger_tokens=porlib.EXPERIMENT_TRIGGER_TOKENS,
            keep_messages=porlib.EXPERIMENT_KEEP_MESSAGES,
            offload_tokens=porlib.EXPERIMENT_OFFLOAD_TOKENS,
        )
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 120}
        collector = porlib.TraceCollector(
            "spike03-b", probes=[porlib.SKILL_BODY_MARKER, "REF-01", "REF-02", "REF-03"]
        )
        error = None
        turn1_end = 0
        turn2_start = 0
        try:
            await collector.stream(
                agent,
                {"messages": [{"role": "user", "content": TURN_1}], "files": porlib.skill_files()},
                config,
            )
            turn1_end = len(collector.events)
            turn2_start = turn1_end + 1
            await collector.stream(
                agent,
                {"messages": [{"role": "user", "content": TURN_2}]},
                config,
            )
        except Exception as exc:  # noqa: BLE001 - the real failure is evidence
            error = f"{type(exc).__name__}: {exc}"
        snapshot = await agent.aget_state(config)
        raw_files = snapshot.values.get("files") or {}
        state = porlib.state_evidence(snapshot.values)
        db = porlib.thread_stats(thread_id)

    for index, event in enumerate(collector.events):
        if event["seq"] <= turn1_end:
            event["turn"] = 1
        else:
            event["turn"] = 2

    summary_calls = _summarization_events(collector)
    summary_starts = [event for event in summary_calls if event["event"] == "on_chat_model_start"]
    summary_inputs_keep_refs = [
        {
            "seq": event["seq"],
            "observed_ref_ids": event.get("observed_ref_ids"),
            "message_count": event.get("message_count"),
        }
        for event in summary_starts
    ]
    summary_outputs = [
        {
            "seq": event["seq"],
            "response_ref_ids": event.get("response_ref_ids"),
            "preview": str(event.get("response_preview"))[:200],
        }
        for event in summary_calls
        if event["event"] == "on_chat_model_end"
    ]
    cutoff = _first_summarization_seq(collector)
    post_compression_reads = [
        event
        for event in _tool_inputs(collector, {"read_reference", "read_file", "grep", "ls"})
        if cutoff is not None and event["seq"] > cutoff
    ]
    reread_refs = [
        event
        for event in post_compression_reads
        if (event.get("tool_args") or {}).get("reference_id", "").startswith("REF-")
        or "REF-" in str(event.get("input"))
        or "/conversation_history/" in str(event.get("input"))
        or "/large_tool_results/" in str(event.get("input"))
    ]
    final_text = state["final_ai_text"]
    citations = porlib.extract_citations(final_text)
    history = _history_sections(raw_files)
    offloaded = _offload_files(raw_files)

    checks = {
        "compression_triggered": bool(summary_calls),
        "compression_multiple_events": len(summary_calls) >= 2,
        "offload_triggered": len(offloaded) > 0,
        "history_file_written": bool(history) and history[0]["summarized_sections"] >= 1,
        "history_keeps_ref_text": any(item["contains_ref_01"] for item in history),
        "agent_reread_after_compression": len(reread_refs) > 0,
        "final_report_present": len(final_text) > 800,
        "final_report_has_risk_code": bool(porlib.RISK_CODE_PATTERN.search(final_text)),
        "final_report_has_ref_citations": len(citations["refs"]) >= 3,
        "no_execution_error": error is None,
    }

    payload = porlib.base_evidence(
        "B: context compression and evidence integrity",
        notes=[
            "实验阈值：压缩 20,000 tokens、保留 6 条消息、工具结果外部化 1,200 tokens。",
            "生产阈值：压缩 111,411 tokens（131,072 应用窗口的 85%）、外部化 20,000 tokens。",
            "两轮用户消息在同一 thread；压缩由框架原生 SummarizationMiddleware 触发，未实现 L1/L2。",
            "摘要保留的 REF 编号、历史文件保留的原文、Agent 是否回查是三个独立事实。",
        ],
    )
    payload.update(
        {
            "run_stamp": stamp,
            "thread_id": thread_id,
            "error": error,
            "checks": checks,
            "thresholds_used": {
                "trigger_tokens": porlib.EXPERIMENT_TRIGGER_TOKENS,
                "keep_messages": porlib.EXPERIMENT_KEEP_MESSAGES,
                "offload_tokens": porlib.EXPERIMENT_OFFLOAD_TOKENS,
                "production_trigger_tokens": porlib.PRODUCTION_TRIGGER_TOKENS,
                "production_offload_tokens": porlib.PRODUCTION_OFFLOAD_TOKENS,
            },
            "turn_boundaries": {"turn1_end_seq": turn1_end, "turn2_start_seq": turn2_start},
            "compression": {
                "model_requests": len(
                    [event for event in summary_calls if event["event"] == "on_chat_model_end"]
                ),
                "events": len(summary_calls),
                "first_event_seq": cutoff,
                "summarization_inputs": summary_inputs_keep_refs,
                "summarization_outputs": summary_outputs,
            },
            "offloaded_tool_results": offloaded,
            "history_files": history,
            "reread_after_compression": [
                {
                    "seq": event["seq"],
                    "turn": event.get("turn"),
                    "name": event.get("name"),
                    "agent": event.get("agent"),
                    "input": event.get("input"),
                }
                for event in reread_refs
            ],
            "citations": citations,
            "risk_codes": sorted(set(porlib.RISK_CODE_PATTERN.findall(final_text))),
            "state": state,
            "workspace": porlib.workspace_inventory(raw_files),
            "postgres": db,
            "ledger": ledger.summary(),
            "collector": collector.output(),
        }
    )
    path = porlib.save_result("b_context_evidence", payload)
    porlib.save_raw_log(f"b_context_{stamp}", collector.events)

    print(f"thread: {thread_id}")
    print(f"result: {path}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    if error:
        print(f"error: {error}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="re-derive file fields from the thread")
    parser.add_argument("--thread", default=None)
    args = parser.parse_args()
    if args.refresh:
        thread = args.thread or json.loads(
            (porlib.RESULTS / "b_context_evidence.json").read_text(encoding="utf-8")
        )["thread_id"]
        asyncio.run(_refresh(thread))
    else:
        asyncio.run(main())
