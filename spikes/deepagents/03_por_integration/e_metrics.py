"""Experiment E: observed run cost and storage overhead.

Offline aggregation over A/B/D evidence plus PostgreSQL table statistics. No
model calls. This is not a benchmark: it only reports what these runs actually
did.

Run from spikes/deepagents/:

    uv run python 03_por_integration/e_metrics.py
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib

RUN_FILES = {
    "A": "a_autonomy.json",
    "B": "b_context_evidence.json",
    "D": "d_recovery.json",
}

QUERY_NOISE = re.compile(r"\s+")


def _load(name: str) -> dict[str, Any] | None:
    path = porlib.RESULTS / name
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _normalize_query(query: str) -> str:
    return QUERY_NOISE.sub(" ", query or "").strip().lower()


def _workspace_files(payload: dict[str, Any]) -> dict[str, int]:
    files = ((payload.get("state") or {}).get("files") or {})
    return {
        path: data.get("chars", 0)
        for path, data in files.items()
        if path.startswith("/workspace/")
    }


def _run_metrics(label: str, payload: dict[str, Any]) -> dict[str, Any]:
    collector = payload.get("collector") or {}
    events = collector.get("events") or []
    model_ends = [event for event in events if event["event"] == "on_chat_model_end"]
    input_sequence = [
        int(((event.get("usage") or {}).get("input_tokens")) or 0) for event in model_ends
    ]
    queries = [
        _normalize_query((event.get("tool_args") or {}).get("query", ""))
        for event in events
        if event.get("event") == "on_tool_start" and event.get("name") == "web_search"
    ]
    duplicate_queries = sorted(
        {query for query, count in Counter(queries).items() if query and count > 1}
    )
    reference_reads = Counter(
        (event.get("tool_args") or {}).get("reference_id")
        for event in events
        if event.get("event") == "on_tool_start" and event.get("name") == "read_reference"
    )
    tool_counts = Counter(
        event.get("name") for event in events if event.get("event") == "on_tool_end"
    )
    usage = collector.get("usage") or {}
    db = porlib.thread_stats(payload["thread_id"])
    workspace = _workspace_files(payload)
    return {
        "source": label,
        "thread_id": payload["thread_id"],
        "duration_s": collector.get("duration_s"),
        "model_requests": sum(usage.get(bucket, {}).get("model_requests", 0)
                              for bucket in ("main", "subagent", "summarization")),
        "usage": usage,
        "tool_calls": dict(tool_counts),
        "total_tool_calls": sum(tool_counts.values()),
        "task_delegations": len(
            [event for event in events if event.get("event") == "on_tool_end" and event.get("name") == "task"]
        ),
        "web_search_queries": len(queries),
        "duplicate_search_queries": duplicate_queries,
        "reference_reads": dict(reference_reads),
        "repeated_reference_reads": {
            ref: count for ref, count in reference_reads.items() if ref and count > 1
        },
        "context_growth": {
            "first_input_tokens": input_sequence[0] if input_sequence else None,
            "max_input_tokens": max(input_sequence) if input_sequence else None,
            "last_input_tokens": input_sequence[-1] if input_sequence else None,
        },
        "workspace_files": workspace,
        "workspace_files_count": len(workspace),
        "workspace_bytes": sum(workspace.values()),
        "postgres": db,
        "storage": {
            "checkpoint_rows": db["checkpoints"]["rows"],
            "checkpoint_json_bytes": db["checkpoints"]["checkpoint_json_bytes"],
            "blob_rows": db["blobs"]["rows"],
            "blob_payload_bytes": db["blobs"]["payload_bytes"],
            "write_rows": db["writes"]["rows"],
            "write_payload_bytes": db["writes"]["payload_bytes"],
            "state_files_total_bytes": sum(
                data.get("chars", 0)
                for data in ((payload.get("state") or {}).get("files") or {}).values()
            ),
        },
    }


def _run_metrics_d(payload: dict[str, Any]) -> dict[str, Any]:
    before = payload.get("before_resume") or {}
    after = payload.get("after_resume") or {}
    before_usage = before.get("usage_from_trace") or {}
    after_usage = after.get("usage_from_trace") or {}
    usage = {}
    for category in ("main", "subagent", "summarization"):
        first = before_usage.get(category) or {}
        second = after_usage.get(category) or {}
        usage[category] = {
            "model_requests": int(first.get("requests") or 0) + int(second.get("requests") or 0),
            "input_tokens": int(first.get("input_tokens") or 0) + int(second.get("input_tokens") or 0),
            "output_tokens": int(first.get("output_tokens") or 0) + int(second.get("output_tokens") or 0),
            "total_tokens": int(first.get("input_tokens") or 0)
            + int(second.get("input_tokens") or 0)
            + int(first.get("output_tokens") or 0)
            + int(second.get("output_tokens") or 0),
        }
    usage["total"] = {
        key: sum(usage[category][key] for category in ("main", "subagent", "summarization"))
        for key in ("model_requests", "input_tokens", "output_tokens", "total_tokens")
    }
    tool_calls: dict[str, int] = {}
    for source in (before.get("trace_counts") or {}, after.get("trace_counts") or {}):
        for name, count in (source.get("tools") or {}).items():
            tool_calls[name] = tool_calls.get(name, 0) + count
    db = porlib.thread_stats(payload["thread_id"])
    workspace = {
        item["path"]: item["chars"] for item in (after.get("workspace") or [])
    }
    return {
        "source": "D",
        "thread_id": payload["thread_id"],
        "duration_s": float((payload.get("initial_child") or {}).get("marker_wait_s") or 0)
        + float((payload.get("resume_child_result") or {}).get("collector_duration_s") or 0),
        "model_requests": usage["total"]["model_requests"],
        "usage": usage,
        "tool_calls": tool_calls,
        "total_tool_calls": sum(tool_calls.values()),
        "task_delegations": len(before.get("task_results") or []),
        "web_search_queries": int(
            ((before.get("trace_counts") or {}).get("tools") or {}).get("web_search", 0)
        ),
        "duplicate_search_queries": [],
        "reference_reads": {},
        "repeated_reference_reads": {},
        "context_growth": {
            "first_input_tokens": None,
            "max_input_tokens": None,
            "last_input_tokens": None,
            "resume_input_tokens": int((after_usage.get("main") or {}).get("input_tokens") or 0),
        },
        "workspace_files": workspace,
        "workspace_files_count": len(workspace),
        "workspace_bytes": sum(workspace.values()),
        "postgres": db,
        "storage": {
            "checkpoint_rows": db["checkpoints"]["rows"],
            "checkpoint_json_bytes": db["checkpoints"]["checkpoint_json_bytes"],
            "blob_rows": db["blobs"]["rows"],
            "blob_payload_bytes": db["blobs"]["payload_bytes"],
            "write_rows": db["writes"]["rows"],
            "write_payload_bytes": db["writes"]["payload_bytes"],
            "state_files_total_bytes": sum(workspace.values()),
        },
        "usage_note": (
            "初始进程已完成请求的 usage 由增量 trace 恢复；终止时受控工具正在执行，"
            "没有在途模型请求。"
        ),
    }


def main() -> None:
    payloads = {label: _load(name) for label, name in RUN_FILES.items()}
    runs = {
        label: _run_metrics_d(payload) if label == "D" else _run_metrics(label, payload)
        for label, payload in payloads.items()
        if payload
    }
    tables = porlib.table_stats()

    total = {
        "model_requests": sum(run["model_requests"] for run in runs.values()),
        "input_tokens": sum(
            run["usage"].get(bucket, {}).get("input_tokens", 0)
            for run in runs.values()
            for bucket in ("main", "subagent", "summarization")
        ),
        "output_tokens": sum(
            run["usage"].get(bucket, {}).get("output_tokens", 0)
            for run in runs.values()
            for bucket in ("main", "subagent", "summarization")
        ),
        "tool_calls": sum(run["total_tool_calls"] for run in runs.values()),
        "duration_s": round(sum(run["duration_s"] or 0 for run in runs.values()), 1),
    }

    observations = [
        "A 使用生产阈值（压缩 111,411 tokens、外部化 20,000 tokens），因此没有触发压缩或外部化；"
        "模型实际输入峰值仍远低于生产阈值。",
        "B 使用低阈值，触发原生摘要 7 次、外部化 3 个工具结果，历史归档 71,067 字符；"
        "压缩后 Agent 进行了 13 次原文回查。",
        "D 在子 Agent 结果已提交、受控工具执行中终止；恢复只花 2 次模型调用，未重跑子 Agent，"
        "但受控工具重执行 1 次。",
        "StateBackend 把文件写入 checkpoint；B 的 112 个 checkpoint / 1.45MB blob / 2.0MB write "
        "说明存储放大明显，且没有自动 GC。",
        "本轮只记录实际数据，不做压力测试，也不与旧版 POR 做 A/B 对照。",
    ]

    result = {
        **porlib.base_evidence(
            "E: observed run cost and storage",
            notes=[
                "全部指标来自 A/B/D 的实际运行证据与 PostgreSQL 表统计，不含估算。",
                "耗时是 collector 观测到的墙钟时间，包含网络检索与模型时延。",
            ],
        ),
        "runs": runs,
        "totals": total,
        "postgres_tables": tables,
        "observations": observations,
        "limitations": [
            "D 初始进程被终止，其最后一次在途模型请求的 Usage 未知，不计入总量。",
            "Token 数来自 provider usage_metadata，未与供应商账单对账。",
            "不同实验的阈值不同，不能把 B 的 Token 直接当作生产预算。",
        ],
    }
    path = porlib.save_result("e_metrics", result)
    print(f"result: {path}")
    for label, run in runs.items():
        print(
            f"  {label}: {run['duration_s']}s model={run['model_requests']} tools={run['total_tool_calls']} "
            f"max_input={run['context_growth']['max_input_tokens']} "
            f"checkpoints={run['storage']['checkpoint_rows']} blobs={run['storage']['blob_payload_bytes']}B"
        )
    print(f"  totals: {json.dumps(total, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
