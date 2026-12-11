"""Experiment D3: native execution trace and observability.

Collects `astream_events` for a manager/subagent run and a summarization run.
The result separates native event fields from information that requires extra
application instrumentation.

Run from the spike project root:

    uv run python 02_durable_execution/d3_observability.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.evidence import save_evidence, utc_now
from common.scripted_model import ScriptedChatModel, ai_message, is_summary_request, tool_message_names
from deepagents import FilesystemMiddleware, create_deep_agent
from deepagents.backends import StateBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

BRIEF_TOKEN = "TRACE-BRIEF-5E8"
RESULT_TOKEN = "TRACE-RESULT-7A2"
EARLY_TOKEN = "TRACE-EARLY-1C9"

EVENT_KINDS = {
    "on_chat_model_start",
    "on_chat_model_end",
    "on_tool_start",
    "on_tool_end",
    "on_tool_error",
}


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block) for block in content
        )
    return str(content)


def _messages(event_input: Any) -> list[Any]:
    messages = event_input.get("messages") if isinstance(event_input, dict) else event_input
    if not isinstance(messages, list):
        return []
    if messages and isinstance(messages[0], (list, tuple)):
        messages = list(messages[0])
    return messages


def _selected_metadata(event: dict[str, Any]) -> dict[str, Any]:
    metadata = event.get("metadata") or {}
    keys = (
        "lc_agent_name",
        "ls_agent_type",
        "ls_model_name",
        "langgraph_node",
        "langgraph_step",
        "checkpoint_ns",
    )
    return {key: metadata.get(key) for key in keys if metadata.get(key) is not None}


async def collect(agent: Any, payload: Any, config: dict[str, Any]) -> tuple[list[dict[str, Any]], float]:
    started = time.perf_counter()
    events: list[dict[str, Any]] = []
    starts: dict[str, float] = {}
    async for event in agent.astream_events(payload, config, version="v2"):
        kind = event.get("event")
        if kind not in EVENT_KINDS:
            continue
        data = event.get("data") or {}
        record: dict[str, Any] = {
            "seq": len(events) + 1,
            "event": kind,
            "name": event.get("name"),
            "run_id": event.get("run_id"),
            "parent_ids": list(event.get("parent_ids") or [])[-2:],
            "metadata": _selected_metadata(event),
        }
        if kind == "on_chat_model_start":
            messages = _messages(data.get("input"))
            record["model"] = data.get("model") or event.get("name")
            record["message_count"] = len(messages)
            record["summary_prompt"] = is_summary_request(messages)
            record["last_message_type"] = type(messages[-1]).__name__ if messages else None
        elif kind == "on_chat_model_end":
            output = data.get("output")
            record["usage"] = getattr(output, "usage_metadata", None)
            record["response_preview"] = _text(getattr(output, "content", ""))[:180]
        elif kind == "on_tool_start":
            starts[event.get("run_id")] = time.perf_counter()
            record["input"] = _text(data.get("input"))[:260]
        elif kind == "on_tool_end":
            start = starts.pop(event.get("run_id"), None)
            record["duration_s"] = round(time.perf_counter() - start, 3) if start else None
            record["output"] = _text(data.get("output"))[:260]
        elif kind == "on_tool_error":
            record["error"] = str(data.get("error"))[:260]
        events.append(record)
    return events, round(time.perf_counter() - started, 3)


async def manager_subagent_run() -> dict[str, Any]:
    def manager(messages):
        names = tool_message_names(messages)
        if "write_file" not in names:
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/brief.md",
                            "content": f"# Brief\n{BRIEF_TOKEN}\n",
                        },
                    }
                ]
            )
        if "task" not in names:
            return ai_message(
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "description": "Read /workspace/brief.md and write /workspace/result.md.",
                            "subagent_type": "observer",
                        },
                    }
                ]
            )
        if "read_file" not in names:
            return ai_message(
                tool_calls=[{"name": "read_file", "args": {"file_path": "/workspace/result.md"}}]
            )
        return ai_message(f"manager final: {BRIEF_TOKEN} {RESULT_TOKEN}")

    def worker(messages):
        names = tool_message_names(messages)
        if "read_file" not in names:
            return ai_message(
                tool_calls=[{"name": "read_file", "args": {"file_path": "/workspace/brief.md"}}]
            )
        if "write_file" not in names:
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/result.md",
                            "content": f"# Result\n{RESULT_TOKEN}\n",
                        },
                    }
                ]
            )
        return ai_message(f"observer done: {RESULT_TOKEN}")

    backend = StateBackend()
    manager_model = ScriptedChatModel(responder=manager, ledger_name="trace-manager")
    worker_model = ScriptedChatModel(responder=worker, ledger_name="trace-worker")
    agent = create_deep_agent(
        model=manager_model,
        tools=[],
        system_prompt="You are an observability test manager.",
        backend=backend,
        subagents=[
            {
                "name": "observer",
                "description": "Reads the brief and writes a result file.",
                "system_prompt": "You are observer. Follow the two file operations.",
                "tools": [],
                "model": worker_model,
            }
        ],
        checkpointer=InMemorySaver(),
        name="trace-manager",
    )
    config = {"configurable": {"thread_id": f"d3-trace-{uuid.uuid4().hex[:8]}"}}
    events, duration = await collect(
        agent, {"messages": [{"role": "user", "content": "write brief, delegate, read result"}]}, config
    )
    snapshot = await agent.aget_state(config)
    return {
        "events": events,
        "duration_s": duration,
        "state": {
            "message_count": len(snapshot.values.get("messages") or []),
            "files": sorted((snapshot.values.get("files") or {}).keys()),
            "final_text": next(
                (
                    str(message.content)
                    for message in reversed(snapshot.values.get("messages") or [])
                    if isinstance(message, AIMessage) and message.content
                ),
                "",
            ),
        },
    }


async def summarization_run() -> dict[str, Any]:
    @tool
    def early_lookup(case_id: str) -> str:
        """Return one small evidence record."""

        return f"EARLY RECORD {case_id}: {EARLY_TOKEN}"

    def responder(messages):
        if is_summary_request(messages):
            return ai_message(f"SUMMARY: {EARLY_TOKEN} retained.")
        if not any(isinstance(message, ToolMessage) for message in messages):
            return ai_message(tool_calls=[{"name": "early_lookup", "args": {"case_id": "trace"}}])
        return ai_message(f"summary run final: {EARLY_TOKEN}")

    backend = StateBackend()
    model = ScriptedChatModel(responder=responder, ledger_name="trace-summary")
    agent = create_deep_agent(
        model=model,
        tools=[early_lookup],
        system_prompt="You are a summarization observability probe.",
        backend=backend,
        middleware=[
            FilesystemMiddleware(backend=backend),
            SummarizationMiddleware(
                model=model,
                backend=backend,
                trigger=("messages", 3),
                keep=("messages", 2),
                trim_tokens_to_summarize=None,
                truncate_args_settings=None,
            ),
        ],
        checkpointer=InMemorySaver(),
        name="trace-summary-agent",
    )
    config = {"configurable": {"thread_id": f"d3-summary-{uuid.uuid4().hex[:8]}"}}
    events, duration = await collect(
        agent, {"messages": [{"role": "user", "content": "call early_lookup then answer"}]}, config
    )
    snapshot = await agent.aget_state(config)
    event = snapshot.values.get("_summarization_event") or {}
    return {
        "events": events,
        "duration_s": duration,
        "state": {
            "message_count": len(snapshot.values.get("messages") or []),
            "files": sorted((snapshot.values.get("files") or {}).keys()),
            "summarization_event": {
                "file_path": event.get("file_path"),
                "cutoff_index": event.get("cutoff_index"),
                "summary_preview": str(getattr(event.get("summary_message"), "content", ""))[:300],
            }
            if event
            else None,
            "final_text": next(
                (
                    str(message.content)
                    for message in reversed(snapshot.values.get("messages") or [])
                    if isinstance(message, AIMessage) and message.content
                ),
                "",
            ),
        },
    }


async def main() -> None:
    trace = await manager_subagent_run()
    summary = await summarization_run()
    trace_events = trace["events"]
    summary_events = summary["events"]
    trace_agents = {
        (event.get("metadata") or {}).get("lc_agent_name")
        for event in trace_events
        if event["event"] == "on_chat_model_start"
    }
    trace_namespaces = {
        (event.get("metadata") or {}).get("checkpoint_ns")
        for event in trace_events
        if (event.get("metadata") or {}).get("checkpoint_ns")
    }
    summary_kinds = {event["event"] for event in summary_events}
    checks = {
        "manager_and_worker_identity_present": {"trace-manager", "observer"}.issubset(trace_agents),
        "subagent_checkpoint_namespace_present": any(
            str(namespace).startswith("tools:") for namespace in trace_namespaces
        ),
        "model_usage_recorded": any(
            event.get("usage") for event in trace_events if event["event"] == "on_chat_model_end"
        ),
        "task_tool_events_recorded": any(
            event["event"] in {"on_tool_start", "on_tool_end"} and event.get("name") == "task"
            for event in trace_events
        ),
        "tool_duration_recorded": any(
            event.get("duration_s") is not None for event in trace_events if event["event"] == "on_tool_end"
        ),
        "file_read_write_events_recorded": {
            "read_file",
            "write_file",
        }.issubset({event.get("name") for event in trace_events if event["event"] == "on_tool_start"}),
        "summary_prompt_model_call_visible": any(
            event.get("summary_prompt") for event in summary_events if event["event"] == "on_chat_model_start"
        ),
        "no_dedicated_summarization_event": not any(
            "summar" in str(event.get("name", "")).lower() or "summar" in str(event.get("event", "")).lower()
            for event in summary_events
        ),
        "summary_state_key_present": bool(summary["state"].get("summarization_event")),
        "summary_history_file_present": any(
            path.startswith("/conversation_history/") for path in summary["state"].get("files", [])
        ),
        "event_kinds_observed": summary_kinds
        == {"on_chat_model_start", "on_chat_model_end", "on_tool_start", "on_tool_end"},
    }
    payload = {
        "experiment": "D3: execution trace and observability",
        "generated_at": utc_now(),
        "manager_subagent": trace,
        "summarization": summary,
        "checks": checks,
        "capability_map": {
            "manager_and_subagent_identity": "native metadata: lc_agent_name, checkpoint_ns, parent_ids",
            "model_call_and_usage": "native on_chat_model_start/end + usage_metadata",
            "tool_args_results_duration": "native on_tool_start/end; duration must be computed by the collector",
            "subagent_delegation": "native on_tool_start/end for the task tool; final artifact carries checkpoint_ns",
            "file_read_write": "native tool events (read_file/write_file); no separate file audit event",
            "summarization": "no dedicated event; visible as a model call with the summary prompt plus state key",
            "interrupt": "not an astream_event; surfaced through stream values/__interrupt__, see D4",
            "final_result": "state/ainvoke result",
        },
        "notes": [
            "The collector is application-side; the framework emits the underlying events.",
            "No LangSmith or other cloud service was used.",
        ],
    }
    path = save_evidence("d3_observability", payload)
    print(f"evidence: {path}")
    print(f"manager events: {len(trace_events)} summary events: {len(summary_events)}")
    print(f"agents: {sorted(agent for agent in trace_agents if agent)}")
    print(f"namespaces: {sorted(namespace for namespace in trace_namespaces if namespace)}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


if __name__ == "__main__":
    asyncio.run(main())
