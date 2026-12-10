"""Experiment D1: native budget middleware.

Covers model/tool call limits, per-graph budget scope (parent vs subagent),
thread-count persistence across processes, parallel tool overshoot and whether
summarization model calls are included. No token estimation is implemented.

Run from the spike project root:

    uv run python 02_durable_execution/d1_budget.py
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.evidence import RESULTS_ROOT, save_evidence, utc_now
from common.faults import spawn_child
from common.ledger import Ledger
from common.pg import open_saver, reset_threads
from common.recording import EventRecorder
from common.scripted_model import ScriptedChatModel, ai_message, tool_message_names
from deepagents import create_deep_agent
from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver


@tool
def ping(topic: str = "budget") -> str:
    """Return a deterministic pong."""

    return f"PONG:{topic}"


def _state_snapshot(snapshot: Any) -> dict[str, Any]:
    values = snapshot.values or {}
    return {
        "thread_model_call_count": values.get("thread_model_call_count"),
        "run_model_call_count": values.get("run_model_call_count"),
        "thread_tool_call_count": values.get("thread_tool_call_count"),
        "run_tool_call_count": values.get("run_tool_call_count"),
        "message_count": len(values.get("messages") or []),
        "messages": [
            {
                "type": type(message).__name__,
                "name": getattr(message, "name", None),
                "preview": str(message.content)[:220],
            }
            for message in (values.get("messages") or [])[-8:]
        ],
        "next": list(snapshot.next or ()),
    }


def _write_child(payload: dict[str, Any]) -> None:
    path = Path(__import__("os").environ["SPIKE_CHILD_RESULT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


async def run_persist_child(phase: str, thread_id: str, experiment: str) -> None:
    ledger = Ledger(experiment)
    model = ScriptedChatModel(
        responder=lambda messages: ai_message(
            tool_calls=[{"name": "ping", "args": {"topic": "persist"}}]
        ),
        ledger=ledger,
        ledger_name="limit-model",
    )
    async with open_saver() as saver:
        agent = create_deep_agent(
            model=model,
            tools=[ping],
            system_prompt="You are a budget persistence probe.",
            middleware=[ModelCallLimitMiddleware(thread_limit=2, exit_behavior="end")],
            checkpointer=saver,
            name="spike02-budget-persist",
        )
        config = {"configurable": {"thread_id": thread_id}}
        await agent.ainvoke(
            {"messages": [{"role": "user", "content": f"run {phase}"}]},
            config,
            durability="sync",
        )
        snapshot = await agent.aget_state(config)
        _write_child(
            {
                "phase": phase,
                "thread_id": thread_id,
                "pid": __import__("os").getpid(),
                "ledger": ledger.summary(),
                "state": _state_snapshot(snapshot),
            }
        )


async def _run_tool_limit(ledger: Ledger) -> dict[str, Any]:
    @tool
    def ping(topic: str = "budget") -> str:
        """Return a deterministic pong and count the real execution."""

        ledger.record("tool_start", "ping", {"topic": topic})
        return f"PONG:{topic}"

    def responder(messages):
        if not any(isinstance(message, ToolMessage) for message in messages):
            return ai_message(
                tool_calls=[
                    {"name": "ping", "args": {"topic": "one"}},
                    {"name": "ping", "args": {"topic": "two"}},
                ]
            )
        return ai_message("tool-limit final")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="tool-limit-model")
    agent = create_deep_agent(
        model=model,
        tools=[ping],
        system_prompt="You are a tool budget probe.",
        middleware=[ToolCallLimitMiddleware(thread_limit=1, exit_behavior="continue")],
        checkpointer=InMemorySaver(),
        name="spike02-tool-budget",
    )
    config = {"configurable": {"thread_id": f"tool-limit-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "call ping twice"}]}, config)
    snapshot = await agent.aget_state(config)
    return {
        "ledger": ledger.summary(),
        "state": _state_snapshot(snapshot),
        "ping_starts": ledger.count("tool_start", "ping"),
        "parallel_calls_requested": 2,
        "executed": ledger.count("tool_start", "ping"),
    }


async def _run_parent_subagent_budget(ledger: Ledger) -> dict[str, Any]:
    def manager_responder(messages):
        if "task" not in tool_message_names(messages):
            return ai_message(
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "description": "Run the budget worker loop.",
                            "subagent_type": "budget-worker",
                        },
                    }
                ]
            )
        return ai_message("parent final")

    worker_model = ScriptedChatModel(
        responder=lambda messages: ai_message(
            tool_calls=[{"name": "ping", "args": {"topic": "worker"}}]
        ),
        ledger=ledger,
        ledger_name="worker-budget-model",
    )
    manager_model = ScriptedChatModel(
        responder=manager_responder, ledger=ledger, ledger_name="manager-budget-model"
    )
    agent = create_deep_agent(
        model=manager_model,
        tools=[],
        system_prompt="You are a parent budget probe.",
        middleware=[ModelCallLimitMiddleware(thread_limit=1, exit_behavior="end")],
        subagents=[
            {
                "name": "budget-worker",
                "description": "Loops on ping until its own model limit ends.",
                "system_prompt": "Call ping repeatedly.",
                "tools": [ping],
                "model": worker_model,
                "middleware": [ModelCallLimitMiddleware(thread_limit=2, exit_behavior="end")],
            }
        ],
        checkpointer=InMemorySaver(),
        name="spike02-parent-budget",
    )
    config = {"configurable": {"thread_id": f"parent-budget-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "delegate to budget-worker"}]}, config)
    snapshot = await agent.aget_state(config)
    artifacts = [
        message.artifact
        for message in (snapshot.values.get("messages") or [])
        if isinstance(message, ToolMessage) and message.artifact
    ]
    sub_state = None
    if artifacts:
        namespace = artifacts[-1].get("checkpoint_ns")
        if namespace:
            sub_snapshot = await agent.aget_state(
                {"configurable": {"thread_id": config["configurable"]["thread_id"], "checkpoint_ns": namespace}}
            )
            sub_state = _state_snapshot(sub_snapshot)
    return {
        "ledger": ledger.summary(),
        "parent_state": _state_snapshot(snapshot),
        "subagent_state": sub_state,
        "subagent_namespace": artifacts[-1].get("checkpoint_ns") if artifacts else None,
    }


async def _run_summary_budget(ledger: Ledger) -> dict[str, Any]:
    from deepagents import FilesystemMiddleware
    from deepagents.backends import StateBackend
    from deepagents.middleware.summarization import SummarizationMiddleware

    backend = StateBackend()
    model = ScriptedChatModel(
        responder=lambda messages: ai_message(
            tool_calls=[{"name": "ping", "args": {"topic": "summary"}}]
        ),
        ledger=ledger,
        ledger_name="summary-budget-model",
    )
    summarization = SummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("messages", 2),
        keep=("messages", 1),
        trim_tokens_to_summarize=None,
        truncate_args_settings=None,
    )
    agent = create_deep_agent(
        model=model,
        tools=[ping],
        system_prompt="You are a summarization budget probe.",
        backend=backend,
        middleware=[
            FilesystemMiddleware(backend=backend),
            summarization,
            ModelCallLimitMiddleware(thread_limit=2, exit_behavior="end"),
        ],
        checkpointer=InMemorySaver(),
        name="spike02-summary-budget",
    )
    config = {"configurable": {"thread_id": f"summary-budget-{uuid.uuid4().hex[:6]}"}}
    recorder = EventRecorder("d1_summary_budget")
    await recorder.stream(agent, {"messages": [{"role": "user", "content": "loop ping"}]}, config)
    snapshot = await agent.aget_state(config)
    summary_calls = sum(
        1 for event in ledger.events("model_call") if json.loads(event["detail"]).get("summary_request")
    )
    return {
        "ledger": ledger.summary(),
        "state": _state_snapshot(snapshot),
        "summary_model_calls": summary_calls,
        "usage": recorder.usage,
        "model_events": [
            {
                "message_count": event.get("message_count"),
                "model": event.get("model"),
            }
            for event in recorder.events
            if event["event"] == "on_chat_model_start"
        ],
    }


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    prefix = f"spike02-d1-{stamp}"
    reset_threads(prefix)
    work = RESULTS_ROOT / "child"
    script = Path(__file__).resolve()
    thread = f"{prefix}-persist"

    initial = spawn_child(
        script,
        ["--child", "persist", "--phase", "initial", "--thread", thread, "--experiment", prefix],
        env={"SPIKE_CHILD_RESULT": str(work / "d1_initial.json")},
        log_path=work / "d1_initial.log",
        marker_path=None,
        timeout=120,
    )
    initial_result = json.loads((work / "d1_initial.json").read_text(encoding="utf-8"))
    resume = spawn_child(
        script,
        ["--child", "persist", "--phase", "resume", "--thread", thread, "--experiment", prefix],
        env={"SPIKE_CHILD_RESULT": str(work / "d1_resume.json")},
        log_path=work / "d1_resume.log",
        marker_path=None,
        timeout=120,
    )
    resume_result = json.loads((work / "d1_resume.json").read_text(encoding="utf-8"))

    tool_limit = await _run_tool_limit(Ledger(f"{prefix}-tool"))
    parent_subagent = await _run_parent_subagent_budget(Ledger(f"{prefix}-parent"))
    summary_budget = await _run_summary_budget(Ledger(f"{prefix}-summary"))

    checks = {
        "thread_limit_stops_at_two_calls": initial_result["ledger"]["by_kind"]["model_call"][
            "limit-model"
        ]
        == 2,
        "thread_limit_persisted_across_process": initial_result["state"][
            "thread_model_call_count"
        ]
        == 2
        and resume_result["state"]["thread_model_call_count"] == 2,
        "resume_adds_no_model_call": resume_result["ledger"]["by_kind"]["model_call"][
            "limit-model"
        ]
        == 2,
        "tool_limit_prevents_parallel_overshoot": tool_limit["ping_starts"] == 1,
        "tool_limit_state_counts": (tool_limit["state"]["thread_tool_call_count"] or {}).get("__all__")
        == 1,
        "parent_limit_does_not_cover_subagent": parent_subagent["ledger"]["by_kind"][
            "model_call"
        ].get("worker-budget-model")
        == 2,
        "parent_model_called_once": parent_subagent["ledger"]["by_kind"]["model_call"][
            "manager-budget-model"
        ]
        == 1,
        "subagent_has_own_limit_state": (parent_subagent["subagent_state"] or {}).get(
            "thread_model_call_count"
        )
        == 2,
        "summary_call_bypasses_model_limit": summary_budget["summary_model_calls"] >= 1
        and summary_budget["state"]["thread_model_call_count"] == 2
        and summary_budget["ledger"]["by_kind"]["model_call"]["summary-budget-model"] > 2,
        "usage_available": summary_budget["usage"]["model_calls"] > 0,
    }

    payload = {
        "experiment": "D1: model/tool call budgets",
        "generated_at": utc_now(),
        "thread": thread,
        "initial_child": initial,
        "initial": initial_result,
        "resume_child": resume,
        "resume": resume_result,
        "tool_limit": tool_limit,
        "parent_subagent": parent_subagent,
        "summary_budget": summary_budget,
        "checks": checks,
        "notes": [
            "ModelCallLimit and ToolCallLimit count calls, not tokens.",
            "Thread counts live in graph state; run counts use UntrackedValue.",
            "Summarization calls its model directly, so the graph model-limit middleware does not see it.",
            "Parallel tool calls in one assistant message are counted and blocked in after_model.",
        ],
    }
    path = save_evidence("d1_budget", payload)
    print(f"evidence: {path}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print("counts:", json.dumps({key: value["ledger"]["counts"] for key, value in {
        "tool_limit": tool_limit,
        "parent_subagent": parent_subagent,
        "summary": summary_budget,
    }.items()}, ensure_ascii=False))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", choices=["persist"])
    parser.add_argument("--phase", default="initial")
    parser.add_argument("--thread", default="")
    parser.add_argument("--experiment", default="")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.child == "persist":
        asyncio.run(run_persist_child(args.phase, args.thread, args.experiment))
    else:
        asyncio.run(main())
