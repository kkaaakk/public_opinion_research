"""Experiment D: large tool-result offloading and history summarization.

Run from the spike project root:

    uv run python 01_native_harness/context_management.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import create_model
from common.recording import EventRecorder, save_result, state_evidence
from deepagents import FilesystemMiddleware, create_deep_agent
from deepagents.backends import StateBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

OFFLOAD_TOKEN = "OFFLOAD-EVIDENCE-9D4F"
EARLY_TOKEN = "EARLY-EVIDENCE-552"


def _bulk_report(topic: str, evidence_id: str) -> str:
    lines = [f"# Bulk archive export: {topic}", "fixture://archive/2026-12"]
    for index in range(1, 401):
        if index == 200:
            lines.append(
                f"row {index:03d}: EVIDENCE-ID={evidence_id}; "
                "verified-source=fixture://archive/2026-12-07"
            )
        else:
            lines.append(
                f"row {index:03d}: deterministic archival note for {topic}; "
                "no additional evidence in this row."
            )
    return "\n".join(lines)


@tool
def bulk_export(topic: str) -> str:
    """Export a large deterministic archive slice for one topic."""

    return _bulk_report(topic, OFFLOAD_TOKEN)


@tool
def evidence_lookup(case_id: str) -> str:
    """Return one small early evidence record for a case."""

    return (
        f"EARLY RECORD for {case_id}: verified complaint cluster detected. "
        f"Evidence id: {EARLY_TOKEN}. Source: fixture://evidence/2026-12-06."
    )


def _tool_messages(values: dict) -> list:
    from langchain_core.messages import ToolMessage

    return [message for message in values.get("messages", []) if isinstance(message, ToolMessage)]


def _tool_start_inputs(recorder: EventRecorder, name: str) -> list[str]:
    return [
        str(event.get("input", ""))
        for event in recorder.events
        if event["event"] == "on_tool_start" and event.get("name") == name
    ]


async def offload_run(model) -> tuple[dict, EventRecorder, dict]:
    backend = StateBackend()
    agent = create_deep_agent(
        model=model,
        tools=[bulk_export],
        system_prompt="You are a context-management test agent. Follow the steps exactly.",
        backend=backend,
        middleware=[FilesystemMiddleware(backend=backend, tool_token_limit_before_evict=500)],
        checkpointer=InMemorySaver(),
        name="spike-offload",
    )
    thread_id = f"spike-d1-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder("context_offload", probes=[OFFLOAD_TOKEN])
    await recorder.stream(
        agent,
        {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Call bulk_export exactly once with topic='EV battery recycling'. "
                        "The result may be saved to a file instead of shown in full. "
                        "Locate that file, read the archived row containing EVIDENCE-ID, "
                        "and report the id and verified-source exactly as written."
                    ),
                }
            ]
        },
        config,
    )
    snapshot = agent.get_state(config)
    state = state_evidence(snapshot.values)

    files = snapshot.values.get("files") or {}
    offload_paths = [path for path in files if path.startswith("/large_tool_results/")]
    bulk_messages = [message for message in _tool_messages(snapshot.values) if message.name == "bulk_export"]
    bulk_content = str(bulk_messages[-1].content) if bulk_messages else ""
    read_inputs = _tool_start_inputs(recorder, "read_file") + _tool_start_inputs(recorder, "grep")
    checks = {
        "large_result_replaced_by_reference": "Tool result too large" in bulk_content
        and "/large_tool_results/" in bulk_content,
        "model_visible_result_has_no_full_payload": OFFLOAD_TOKEN not in bulk_content
        and len(bulk_content) < 4000,
        "full_payload_saved_in_backend": any(
            OFFLOAD_TOKEN in (files[path] or {}).get("content", "") for path in offload_paths
        ),
        "agent_read_offloaded_file": any(
            path in argument for path in offload_paths for argument in read_inputs
        ),
        "final_answer_uses_offloaded_evidence": OFFLOAD_TOKEN in state["final_ai_text"]
        and "fixture://archive/2026-12-07" in state["final_ai_text"],
    }
    evidence = {
        "thread_id": thread_id,
        "offload_paths": offload_paths,
        "tool_message_preview": bulk_content[:1500],
        "tool_message_chars": len(bulk_content),
        "read_inputs": read_inputs,
        "state": state,
        "checks": checks,
    }
    return evidence, recorder, checks


async def summarization_run(model) -> tuple[dict, EventRecorder, dict]:
    backend = StateBackend()
    summarization = SummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("messages", 5),
        keep=("messages", 2),
        trim_tokens_to_summarize=None,
        truncate_args_settings=None,
    )
    agent = create_deep_agent(
        model=model,
        tools=[evidence_lookup, bulk_export],
        system_prompt=(
            "You are an audit-oriented research agent. When a summarization notice is "
            "present, you must verify early evidence ids against the archived conversation "
            "history file instead of relying on memory."
        ),
        backend=backend,
        middleware=[summarization],
        checkpointer=InMemorySaver(),
        name="spike-summary",
    )
    thread_id = f"spike-d2-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder("context_summarization", probes=[EARLY_TOKEN])
    await recorder.stream(
        agent,
        {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Step 1: call evidence_lookup for case 'EV-battery-2026-12'. "
                        "Step 2: after it returns, call bulk_export with topic "
                        "'EV battery recycling' and the evidence id it gave you. "
                        "Step 3: after bulk_export returns, check for a summarization "
                        "notice. If one is present, read the conversation history file "
                        "it names, find the archived early record, and quote its exact "
                        "evidence id and source in your final answer. Do not answer from "
                        "memory."
                    ),
                }
            ]
        },
        config,
    )
    snapshot = agent.get_state(config)
    state = state_evidence(snapshot.values)
    event = snapshot.values.get("_summarization_event") or {}
    history_path = event.get("file_path")
    summary_message = event.get("summary_message")
    summary_text = str(getattr(summary_message, "content", "")) if summary_message else ""
    files = snapshot.values.get("files") or {}
    history_content = (files.get(history_path) or {}).get("content", "") if history_path else ""
    read_inputs = _tool_start_inputs(recorder, "read_file")
    checks = {
        "summarization_triggered": bool(event),
        "summary_references_history_file": bool(history_path and history_path.startswith("/conversation_history/")),
        "full_history_preserved_in_backend": EARLY_TOKEN in history_content,
        "summary_retained_early_fact": EARLY_TOKEN in summary_text,
        "agent_read_history_file": bool(history_path)
        and any(history_path in argument for argument in read_inputs),
        "final_answer_uses_early_fact": EARLY_TOKEN in state["final_ai_text"],
        "raw_state_messages_preserved": state["message_count"] >= 6,
    }
    evidence = {
        "thread_id": thread_id,
        "summarization_event": state.get("summarization_event"),
        "history_path": history_path,
        "history_chars": len(history_content),
        "history_section_count": history_content.count("## Summarized at"),
        "summary_contains_early_token": EARLY_TOKEN in summary_text,
        "read_inputs": read_inputs,
        "state": state,
        "checks": checks,
    }
    return evidence, recorder, checks


async def main() -> None:
    model = create_model(max_tokens=2048)
    offload_evidence, offload_recorder, offload_checks = await offload_run(model)
    summary_evidence, summary_recorder, summary_checks = await summarization_run(model)
    checks = {
        **{f"offload::{key}": value for key, value in offload_checks.items()},
        **{f"summary::{key}": value for key, value in summary_checks.items()},
    }
    result = offload_recorder.export(
        {
            "offload_run": offload_evidence,
            "summarization_run": summary_evidence,
            "summarization_usage": summary_recorder.usage,
            "checks": checks,
        },
        notes=[
            "Offload threshold was lowered to 500 tokens to trigger cheaply; the default is 20,000.",
            "Summarization used message-count triggers to avoid a large token spend.",
            "Summary retention, archived original text and successful re-read are reported separately.",
        ],
    )
    result["events"] = offload_recorder.events + summary_recorder.events
    path = save_result("context_management", result)

    print(f"result: {path}")
    print(f"usage:  {offload_recorder.summary_line()} (+ summary run {summary_recorder.summary_line()})")
    for check, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check}")


if __name__ == "__main__":
    asyncio.run(main())
