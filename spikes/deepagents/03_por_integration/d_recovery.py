"""Experiment D: real process termination and checkpoint recovery.

The initial child is killed with `taskkill /T /F` while the controlled slow tool
is running, after both subagents have returned. A second child resumes the same
PostgreSQL thread with `ainvoke(None)` and must reuse the committed subagent
results, the workspace files and the evidence.

Run from spikes/deepagents/:

    uv run python 03_por_integration/d_recovery.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib
from common.faults import spawn_child
from d_child import _state_payload as child_state_payload

CHILD = Path(__file__).resolve().parent / "d_child.py"
WORK = porlib.RESULTS / "child"
MARKERS = porlib.RESULTS / "markers"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"error": "child result missing"}
    return json.loads(path.read_text(encoding="utf-8"))


def _read_trace(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _counts(events: list[dict[str, Any]], kind: str) -> int:
    return sum(1 for event in events if event.get("event") == kind)


def _subagent_calls(events: list[dict[str, Any]]) -> int:
    return sum(
        1
        for event in events
        if event.get("event") == "on_chat_model_end"
        and str(event.get("checkpoint_ns") or "").startswith("tools:")
    )


def _tool_names(events: list[dict[str, Any]], kind: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        if event.get("event") == kind:
            name = event.get("name") or "unknown"
            counts[name] = counts.get(name, 0) + 1
    return counts


def _trace_usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate provider usage from the incrementally flushed child trace."""

    buckets = {
        "main": {"requests": 0, "requests_with_usage": 0, "input_tokens": 0, "output_tokens": 0},
        "subagent": {"requests": 0, "requests_with_usage": 0, "input_tokens": 0, "output_tokens": 0},
        "summarization": {"requests": 0, "requests_with_usage": 0, "input_tokens": 0, "output_tokens": 0},
    }
    for event in events:
        if event.get("event") != "on_chat_model_end":
            continue
        if event.get("is_summarization"):
            category = "summarization"
        elif str(event.get("checkpoint_ns") or "").startswith("tools:"):
            category = "subagent"
        else:
            category = "main"
        bucket = buckets[category]
        bucket["requests"] += 1
        usage = event.get("usage") or {}
        if usage:
            bucket["requests_with_usage"] += 1
            bucket["input_tokens"] += int(usage.get("input_tokens") or 0)
            bucket["output_tokens"] += int(usage.get("output_tokens") or 0)
    buckets["total"] = {
        key: sum(buckets[bucket][key] for bucket in ("main", "subagent", "summarization"))
        for key in ("requests", "requests_with_usage", "input_tokens", "output_tokens")
    }
    return buckets


def _refresh() -> None:
    path = porlib.RESULTS / "d_recovery.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    stamp = payload["run_stamp"]
    initial_trace = WORK / f"d_{stamp}_initial.jsonl"
    resume_trace = WORK / f"d_{stamp}_resume.jsonl"
    payload["before_resume"]["usage_from_trace"] = _trace_usage(_read_trace(initial_trace))
    payload["after_resume"]["usage_from_trace"] = _trace_usage(_read_trace(resume_trace))
    payload["unknown_usage"]["note"] = (
        "初始进程被终止；已完成的模型请求 usage 由增量 trace 恢复。终止时受控工具正在执行，"
        "没有在途模型请求，因此本 run 的已完成请求 usage 完整。"
    )
    porlib.save_result("d_recovery", payload)
    print(f"refreshed: {path}")
    print(json.dumps(payload["before_resume"]["usage_from_trace"]["total"], ensure_ascii=False))
    print(json.dumps(payload["after_resume"]["usage_from_trace"]["total"], ensure_ascii=False))


async def _inspect(thread_id: str, experiment: str) -> dict[str, Any]:
    async with porlib.open_saver() as saver:
        agent, _references, _tools = porlib.assemble(
            ledger=porlib.Ledger(experiment),
            checkpointer=saver,
            trigger_tokens=porlib.PRODUCTION_TRIGGER_TOKENS,
            keep_messages=porlib.PRODUCTION_KEEP_MESSAGES,
            offload_tokens=porlib.PRODUCTION_OFFLOAD_TOKENS,
            include_slow_scan=True,
        )
        snapshot = await agent.aget_state({"configurable": {"thread_id": thread_id}})
        parent_state = child_state_payload(snapshot)
        subgraphs = []
        checkpoints = porlib.thread_checkpoints(thread_id, limit=80)
        for namespace in sorted({item["checkpoint_ns"] for item in checkpoints if item["checkpoint_ns"]}):
            try:
                sub = await agent.aget_state(
                    {"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}
                )
                subgraphs.append(
                    {
                        "namespace": namespace,
                        "message_count": len(sub.values.get("messages") or []),
                        "next": list(sub.next or ()),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - namespace reads are evidence
                subgraphs.append({"namespace": namespace, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "state": parent_state,
        "db": porlib.thread_stats(thread_id),
        "checkpoints": checkpoints,
        "subgraphs": subgraphs,
    }


def _workspace_files(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"path": path, "chars": data["chars"]}
        for path, data in state.get("files", {}).items()
        if path.startswith("/workspace/")
    ]


def _task_results(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [message for message in state.get("tool_messages", []) if message["name"] == "task"]


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    experiment = f"spike03-d-{stamp}"
    thread_id = experiment
    ledger = porlib.Ledger(experiment)
    initial_result = WORK / f"d_{stamp}_initial.json"
    resume_result = WORK / f"d_{stamp}_resume.json"
    initial_trace = WORK / f"d_{stamp}_initial.jsonl"
    resume_trace = WORK / f"d_{stamp}_resume.jsonl"
    marker = MARKERS / "d-d_slow_scan.reached"

    initial = spawn_child(
        CHILD,
        [],
        env={
            "SPIKE_PHASE": "initial",
            "SPIKE_THREAD": thread_id,
            "SPIKE_EXPERIMENT": experiment,
            "SPIKE_FAULT_POINT": "d_slow_scan",
            "SPIKE_MARKERS": str(MARKERS),
            "SPIKE_ATTEMPT": "d",
            "SPIKE_CHILD_RESULT": str(initial_result),
            "SPIKE_TRACE": str(initial_trace),
        },
        log_path=WORK / f"d_{stamp}_initial.log",
        marker_path=marker,
        timeout=420,
    )
    before = await _inspect(thread_id, experiment)
    initial_trace_events = _read_trace(initial_trace)
    before_state = before["state"]

    resume = spawn_child(
        CHILD,
        [],
        env={
            "SPIKE_PHASE": "resume",
            "SPIKE_THREAD": thread_id,
            "SPIKE_EXPERIMENT": experiment,
            "SPIKE_FAULT_POINT": "none",
            "SPIKE_CHILD_RESULT": str(resume_result),
            "SPIKE_TRACE": str(resume_trace),
        },
        log_path=WORK / f"d_{stamp}_resume.log",
        marker_path=None,
        timeout=420,
    )
    after = await _inspect(thread_id, experiment)
    resumed = _read_json(resume_result)
    resume_trace_events = _read_trace(resume_trace)
    ledger_summary = ledger.summary()

    final_text = after["state"].get("final_ai_text", "")
    citations = porlib.extract_citations(final_text)
    task_results_before = _task_results(before_state)
    workspace_before = _workspace_files(before_state)
    workspace_after = _workspace_files(after["state"])
    checks = {
        "killed_not_exited_normally": initial["killed"] and initial["marker_seen"],
        "subagents_completed_before_kill": len(task_results_before) >= 2
        and all(message["chars"] > 40 for message in task_results_before),
        "workspace_written_before_kill": len(workspace_before) >= 2,
        "resume_completed_without_error": resume["exit_code"] == 0 and not resumed.get("error"),
        "same_thread_advanced": after["db"]["checkpoints"]["rows"]
        > before["db"]["checkpoints"]["rows"],
        "workspace_survived": len(workspace_after) >= len(workspace_before),
        "committed_subagent_results_reused": _subagent_calls(resume_trace_events) == 0,
        "interrupted_tool_re_executed": _tool_names(resume_trace_events, "on_tool_start").get(
            "slow_evidence_scan", 0
        )
        == 1,
        "final_report_present": len(final_text) > 800,
        "final_report_has_ref_citations": len(citations["refs"]) >= 3,
        "final_report_has_risk_code": bool(porlib.RISK_CODE_PATTERN.search(final_text)),
    }

    payload = {
        **porlib.base_evidence(
            "D: real process termination and checkpoint recovery",
            notes=[
                "故障点由受控慢工具 slow_evidence_scan 构造，父进程用 taskkill /T /F 终止整个进程树。",
                "初始进程在两个子 Agent 已返回且 workspace 已写入后终止；恢复进程用同一 thread 执行 ainvoke(None)。",
                "初始进程内的 collector 与在途模型请求的 Usage 随进程消失，标为 unknown，不按 0 处理。",
            ],
        ),
        "run_stamp": stamp,
        "thread_id": thread_id,
        "fault_point": "d_slow_scan",
        "initial_child": initial,
        "initial_child_result": _read_json(initial_result),
        "resume_child": resume,
        "resume_child_result": resumed,
        "checks": checks,
        "before_resume": {
            "state": before_state,
            "db": before["db"],
            "checkpoints": before["checkpoints"][:5],
            "subgraphs": before["subgraphs"],
            "task_results": task_results_before,
            "workspace": workspace_before,
            "usage_from_trace": _trace_usage(initial_trace_events),
            "trace_counts": {
                "model_starts": _counts(initial_trace_events, "on_chat_model_start"),
                "model_ends": _counts(initial_trace_events, "on_chat_model_end"),
                "subagent_model_calls": _subagent_calls(initial_trace_events),
                "tools": _tool_names(initial_trace_events, "on_tool_start"),
            },
        },
        "after_resume": {
            "state": after["state"],
            "db": after["db"],
            "workspace": workspace_after,
            "task_results": _task_results(after["state"]),
            "trace_counts": {
                "model_starts": _counts(resume_trace_events, "on_chat_model_start"),
                "model_ends": _counts(resume_trace_events, "on_chat_model_end"),
                "subagent_model_calls": _subagent_calls(resume_trace_events),
                "tools": _tool_names(resume_trace_events, "on_tool_start"),
            },
            "usage": resumed.get("usage"),
            "usage_from_trace": _trace_usage(resume_trace_events),
        },
        "execution_delta": {
            "resume_model_requests": _counts(resume_trace_events, "on_chat_model_end"),
            "resume_subagent_model_requests": _subagent_calls(resume_trace_events),
            "resume_tool_starts": _tool_names(resume_trace_events, "on_tool_start"),
            "resume_duration_s": resumed.get("collector_duration_s"),
        },
        "unknown_usage": {
            "initial_process_model_requests": _counts(initial_trace_events, "on_chat_model_end"),
            "note": "初始进程被终止，最后一次在途模型请求与进程内汇总的 Usage 未知；不按 0 处理，不做估算。",
        },
        "ledger": ledger_summary,
        "citations": citations,
        "risk_codes": sorted(set(porlib.RISK_CODE_PATTERN.findall(final_text))),
        "final_report_chars": len(final_text),
    }
    path = porlib.save_result("d_recovery", payload)
    print(f"thread: {thread_id}")
    print(f"result: {path}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print(f"initial killed={initial['killed']} marker={initial['marker_seen']} "
          f"marker_wait={initial['marker_wait_s']}s")
    print(f"resume exit={resume['exit_code']} error={resumed.get('error')}")


if __name__ == "__main__":
    if "--refresh" in sys.argv:
        _refresh()
    else:
        asyncio.run(main())
