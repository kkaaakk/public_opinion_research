"""Experiment C: trace association and actual usage across the runs.

This is an offline projection over the sanitized evidence produced by A, B and
(later) D. It does not call a model. Tokens come from the provider
`usage_metadata` carried by each model response; no provider invoice is used, so
this is not billing reconciliation.

Run from spikes/deepagents/:

    uv run python 03_por_integration/c_trace_usage.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib

RUN_FILES = {
    "A": "a_autonomy.json",
    "B": "b_context_evidence.json",
    "D": "d_recovery.json",
}


def _load(name: str) -> dict[str, Any] | None:
    path = porlib.RESULTS / name
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _category(event: dict[str, Any]) -> str:
    if event.get("is_summarization"):
        return "summarization"
    if str(event.get("checkpoint_ns") or "").startswith("tools:"):
        return "subagent"
    return "main"


def _usage(event: dict[str, Any]) -> dict[str, int]:
    usage = event.get("usage") or {}
    details = usage.get("input_token_details") or {}
    return {
        "input": int(usage.get("input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
        "total": int(usage.get("total_tokens") or 0),
        "cache_read": int(details.get("cache_read") or 0),
    }


def _analyze_run(label: str, payload: dict[str, Any]) -> dict[str, Any]:
    collector = payload.get("collector") or {}
    events = collector.get("events") or []
    starts = [event for event in events if event["event"] == "on_chat_model_start"]
    ends = [event for event in events if event["event"] == "on_chat_model_end"]
    start_ids = {event["run_id"] for event in starts}
    end_ids = {event["run_id"] for event in ends}

    by_category: dict[str, dict[str, Any]] = {
        category: {"requests": 0, "input": 0, "output": 0, "total": 0, "cache_read": 0}
        for category in ("main", "subagent", "summarization")
    }
    by_agent: dict[str, dict[str, Any]] = {}
    for event in ends:
        category = _category(event)
        usage = _usage(event)
        bucket = by_category[category]
        bucket["requests"] += 1
        for key in ("input", "output", "total", "cache_read"):
            bucket[key] += usage[key]
        agent = event.get("agent") or category
        if category == "summarization":
            agent = "summarization"
        record = by_agent.setdefault(
            agent, {"requests": 0, "input": 0, "output": 0, "cache_read": 0, "tools": {}}
        )
        record["requests"] += 1
        record["input"] += usage["input"]
        record["output"] += usage["output"]
        record["cache_read"] += usage["cache_read"]

    tool_starts = {
        event["run_id"]: event for event in events if event["event"] == "on_tool_start"
    }
    tool_calls: dict[str, int] = {}
    tool_failures: dict[str, int] = {}
    for event in events:
        if event["event"] != "on_tool_end":
            continue
        name = event.get("name") or "unknown"
        tool_calls[name] = tool_calls.get(name, 0) + 1
        agent = event.get("agent") or "main"
        by_agent.setdefault(agent, {"requests": 0, "input": 0, "output": 0, "cache_read": 0, "tools": {}})
        by_agent[agent]["tools"][name] = by_agent[agent]["tools"].get(name, 0) + 1
        output = str(event.get("output") or "")
        if output.startswith("Error") or "failed" in output[:120].lower():
            tool_failures[name] = tool_failures.get(name, 0) + 1

    tasks = []
    for event in events:
        if event["event"] != "on_tool_end" or event.get("name") != "task":
            continue
        start = tool_starts.get(event["run_id"]) or {}
        tasks.append(
            {
                "subagent_type": (start.get("tool_args") or {}).get("subagent_type"),
                "duration_s": event.get("duration_s"),
                "result_chars": len(str(event.get("output") or "")),
            }
        )

    workspace_io = {"read": [], "write": []}
    for event in events:
        if event["event"] != "on_tool_start":
            continue
        args = event.get("tool_args") or {}
        path = str(args.get("file_path") or "")
        if not path.startswith("/workspace/"):
            continue
        action = "write" if event.get("name") in {"write_file", "edit_file"} else "read"
        workspace_io[action].append({"agent": event.get("agent"), "path": path})

    artifacts = []
    files = ((payload.get("state") or {}).get("files") or {})
    for path, data in files.items():
        if path.startswith("/workspace/"):
            artifacts.append({"path": path, "chars": data.get("chars")})

    return {
        "source": label,
        "thread_id": payload.get("thread_id"),
        "duration_s": collector.get("duration_s"),
        "logical_model_calls": len(starts),
        "physical_model_requests": len(end_ids),
        "started_without_end": sorted(start_ids - end_ids),
        "unknown_usage_requests": len(end_ids - {event["run_id"] for event in ends if event.get("usage")}),
        "usage_by_category": by_category,
        "usage_by_agent": by_agent,
        "tool_calls": tool_calls,
        "tool_failures": tool_failures,
        "task_delegations": tasks,
        "workspace_io": workspace_io,
        "final_artifacts": artifacts,
        "final_report_chars": len((payload.get("state") or {}).get("final_ai_text") or ""),
        "summarization_requests": by_category["summarization"]["requests"],
    }


def _trace_bucket(trace: dict[str, Any] | None, category: str) -> dict[str, int]:
    bucket = (trace or {}).get(category) or {}
    return {
        "requests": int(bucket.get("requests") or 0),
        "input": int(bucket.get("input_tokens") or 0),
        "output": int(bucket.get("output_tokens") or 0),
        "total": int(bucket.get("input_tokens") or 0) + int(bucket.get("output_tokens") or 0),
        "cache_read": 0,
    }


def _analyze_d(payload: dict[str, Any]) -> dict[str, Any]:
    before = payload.get("before_resume") or {}
    after = payload.get("after_resume") or {}
    before_usage = before.get("usage_from_trace") or {}
    after_usage = after.get("usage_from_trace") or {}
    usage_by_category = {}
    for category in ("main", "subagent", "summarization"):
        first = _trace_bucket(before_usage, category)
        second = _trace_bucket(after_usage, category)
        usage_by_category[category] = {
            key: first[key] + second[key]
            for key in ("requests", "input", "output", "total", "cache_read")
        }
    tool_calls: dict[str, int] = {}
    for source in (before.get("trace_counts") or {}, after.get("trace_counts") or {}):
        for name, count in (source.get("tools") or {}).items():
            tool_calls[name] = tool_calls.get(name, 0) + count
    artifacts = [
        {"path": path, "chars": data.get("chars")}
        for path, data in ((after.get("state") or {}).get("files") or {}).items()
        if path.startswith("/workspace/")
    ]
    logical = int((before.get("trace_counts") or {}).get("model_ends") or 0) + int(
        (after.get("trace_counts") or {}).get("model_ends") or 0
    )
    return {
        "source": "D",
        "thread_id": payload.get("thread_id"),
        "duration_s": round(
            float((payload.get("initial_child") or {}).get("marker_wait_s") or 0)
            + float((payload.get("resume_child_result") or {}).get("collector_duration_s") or 0),
            3,
        ),
        "logical_model_calls": logical,
        "physical_model_requests": logical,
        "started_without_end": [],
        "unknown_usage_requests": 0,
        "usage_by_category": usage_by_category,
        "usage_by_agent": {
            "main": _trace_bucket(before_usage, "main") | _trace_bucket(after_usage, "main"),
            "evidence-researcher+stakeholder-analyst": _trace_bucket(before_usage, "subagent"),
            "summarization": _trace_bucket(before_usage, "summarization"),
        },
        "tool_calls": tool_calls,
        "tool_failures": {},
        "task_delegations": [
            {"subagent_type": None, "duration_s": None, "result_chars": message.get("chars")}
            for message in (before.get("task_results") or [])
        ],
        "workspace_io": {"read": [], "write": []},
        "final_artifacts": artifacts,
        "final_report_chars": payload.get("final_report_chars"),
        "summarization_requests": usage_by_category["summarization"]["requests"],
        "usage_note": (
            "初始进程的已完成模型请求 usage 由增量 trace 恢复；终止时受控工具正在执行，"
            "没有在途模型请求。"
        ),
    }


def main() -> None:
    payloads = {label: _load(name) for label, name in RUN_FILES.items()}
    runs = {
        label: _analyze_d(payload) if label == "D" else _analyze_run(label, payload)
        for label, payload in payloads.items()
        if payload is not None
    }
    total = {
        key: sum(run["usage_by_category"][category][key]
                 for run in runs.values()
                 for category in ("main", "subagent", "summarization"))
        for key in ("input", "output", "total", "cache_read")
    }
    total["requests"] = sum(
        run["usage_by_category"][category]["requests"]
        for run in runs.values()
        for category in ("main", "subagent", "summarization")
    )

    recovery_unknown = None
    if payloads.get("D"):
        d = payloads["D"]
        killed = d.get("initial_child") or {}
        recovery_unknown = {
            "killed_pid": killed.get("pid"),
            "killed_process_usage": "unknown",
            "reason": (
                "原始子进程被 taskkill 终止；进程内的 collector 与最后一次模型请求的 usage 随进程"
                "消失，不按 0 消耗处理，也不做估算。恢复进程的 usage 单独记录。"
            ),
        }

    result = {
        **porlib.base_evidence(
            "C: trace association and actual usage",
            notes=[
                "只读取 A/B/D 的脱敏证据，不重新调用模型。",
                "Usage 来自每次模型响应的 provider usage_metadata；未使用供应商账单接口，因此不做计费对账。",
                "logical_model_calls 按 on_chat_model_start 计数，physical_model_requests 按唯一 run_id 计数；两者不等时标注重试或中断。",
            ],
        ),
        "sources": {label: name for label, name in RUN_FILES.items() if payloads.get(label)},
        "runs": runs,
        "totals": total,
        "recovery_usage": recovery_unknown,
        "consistency": {
            "usage_source": "provider usage_metadata on each model response",
            "billing_reconciliation": "not performed",
            "retry_or_duplicate_requests": {
                label: {
                    "logical": run["logical_model_calls"],
                    "physical": run["physical_model_requests"],
                    "unmatched": run["started_without_end"],
                }
                for label, run in runs.items()
            },
        },
    }
    path = porlib.save_result("c_trace_usage", result)
    print(f"result: {path}")
    for label, run in runs.items():
        print(
            f"  {label}: logical={run['logical_model_calls']} physical={run['physical_model_requests']} "
            f"input={run['usage_by_category']['main']['input'] + run['usage_by_category']['subagent']['input'] + run['usage_by_category']['summarization']['input']} "
            f"tools={sum(run['tool_calls'].values())} tasks={len(run['task_delegations'])}"
        )
    print(f"  total: requests={total['requests']} input={total['input']} output={total['output']}")


if __name__ == "__main__":
    main()
