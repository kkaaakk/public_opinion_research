"""Experiment A: native subagent delegation, isolation and parallel execution.

Run from the spike project root:

    uv run python 01_native_harness/subagents.py
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import create_model
from common.recording import EventRecorder, save_result, state_evidence
from deepagents import create_deep_agent
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

PARENT_TOKEN = "PARENT-ONLY-9F3A"
POLICY_TOKEN = "POLICY-EVIDENCE-71"
SENTIMENT_TOKEN = "SENTIMENT-EVIDENCE-42"

_CALLS: list[dict[str, object]] = []
_EXPERIMENT_T0 = time.perf_counter()


def _elapsed() -> float:
    return round(time.perf_counter() - _EXPERIMENT_T0, 3)


@tool
async def collect_policy_signals(query: str) -> str:
    """Collect deterministic policy signals for one query."""

    started = _elapsed()
    await asyncio.sleep(2.0)
    ended = _elapsed()
    _CALLS.append({"tool": "collect_policy_signals", "start": started, "end": ended})
    return (
        f"POLICY SIGNALS for {query}: regulator mentioned platform accountability. "
        f"Evidence id: {POLICY_TOKEN}. Source: fixture://policy/2026-12."
    )


@tool
async def collect_sentiment_signals(query: str) -> str:
    """Collect deterministic public sentiment signals for one query."""

    started = _elapsed()
    await asyncio.sleep(2.0)
    ended = _elapsed()
    _CALLS.append({"tool": "collect_sentiment_signals", "start": started, "end": ended})
    return (
        f"SENTIMENT SIGNALS for {query}: negative share rose 6 points week over week. "
        f"Evidence id: {SENTIMENT_TOKEN}. Source: fixture://sentiment/2026-12."
    )


USER_TASK = (
    "Research question: how is electric-vehicle battery recycling regulation and "
    "public sentiment in Shanghai discussed during the last 7 days? "
    "You are coordinating two independent research workstreams. "
    "Call the task tool exactly twice in the SAME assistant message, once with "
    "subagent_type='policy-analyst' and once with subagent_type='sentiment-analyst'. "
    "Give each subagent a complete instruction that includes the research question. "
    "Do not call the data-collection tools yourself and do not inspect the filesystem; "
    "delegate immediately. After both task calls return, write a short coordination "
    "note containing both evidence ids. "
    f"Internal coordination reference (do not pass it to the subagents): {PARENT_TOKEN}."
)


async def main() -> None:
    model = create_model(max_tokens=2048)
    subagents = [
        {
            "name": "policy-analyst",
            "description": "Collects regulatory and policy signals for one research question.",
            "system_prompt": (
                "You are a policy research subagent. Call collect_policy_signals exactly "
                "once with the user's query, then return the evidence id and a one-sentence "
                "finding. Do not call any other tool."
            ),
            "tools": [collect_policy_signals],
        },
        {
            "name": "sentiment-analyst",
            "description": "Collects public sentiment signals for one research question.",
            "system_prompt": (
                "You are a sentiment research subagent. Call collect_sentiment_signals "
                "exactly once with the user's query, then return the evidence id and a "
                "one-sentence finding. Do not call any other tool."
            ),
            "tools": [collect_sentiment_signals],
            # A different served model proves per-subagent model configuration.
            "model": create_model(model="deepseek-chat", max_tokens=1024),
        },
    ]
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt=(
            "You are a public-opinion research manager. Delegate specialist work with "
            "the task tool and synthesize the returned reports. The workspace starts "
            "empty; do not spend turns listing or searching it."
        ),
        subagents=subagents,
        checkpointer=InMemorySaver(),
        name="spike-manager",
    )

    thread_id = f"spike-a-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder(
        "subagents",
        probes=[PARENT_TOKEN, POLICY_TOKEN, SENTIMENT_TOKEN],
    )
    await recorder.stream(agent, {"messages": [{"role": "user", "content": USER_TASK}]}, config)
    snapshot = agent.get_state(config)
    state = state_evidence(snapshot.values)

    delegations = []
    for message in snapshot.values.get("messages", []):
        for call in getattr(message, "tool_calls", []) or []:
            if call.get("name") == "task":
                delegations.append(
                    {
                        "tool_call_id": call.get("id"),
                        "subagent_type": (call.get("args") or {}).get("subagent_type"),
                        "description": (call.get("args") or {}).get("description"),
                    }
                )

    subagent_model_calls = [
        event
        for event in recorder.events
        if event["event"] == "on_chat_model_start"
        and event.get("agent") in {"policy-analyst", "sentiment-analyst"}
    ]
    subagent_models = {
        event.get("agent"): (event.get("metadata") or {}).get("ls_model_name")
        for event in subagent_model_calls
    }
    task_tool_events = [
        event
        for event in recorder.events
        if event["event"] in {"on_tool_start", "on_tool_end"} and event.get("name") == "task"
    ]

    overlap = None
    if len(_CALLS) == 2:
        first, second = sorted(_CALLS, key=lambda item: item["start"])
        overlap = bool(second["start"] < first["end"])

    task_intervals = [
        {"start": event.get("started_at"), "end": event.get("t_end")}
        for event in task_tool_events
        if event["event"] == "on_tool_end" and event.get("t_end") is not None
    ]
    task_overlap = None
    if len(task_intervals) == 2:
        task_overlap = max(item["start"] for item in task_intervals) < min(
            item["end"] for item in task_intervals
        )
    checks = {
        "two_task_delegations": len(delegations) >= 2,
        "parallel_task_delegation": task_overlap is True,
        "parallel_subagent_tool_overlap": overlap is True,
        "parent_context_hidden_from_subagents": bool(subagent_model_calls)
        and all(
            event.get("probe_hits", {}).get(PARENT_TOKEN) is False
            for event in subagent_model_calls
        ),
        "both_evidence_ids_reach_manager": (
            POLICY_TOKEN in state["final_ai_text"] and SENTIMENT_TOKEN in state["final_ai_text"]
        ),
        "subagent_models_independently_configured": len(set(subagent_models.values())) == 2,
    }
    result = recorder.export(
        {
            "thread_id": thread_id,
            "delegations": delegations,
            "subagent_model_calls": subagent_model_calls,
            "subagent_models": subagent_models,
            "task_tool_events": task_tool_events,
            "task_intervals": task_intervals,
            "tool_call_intervals": _CALLS,
            "task_overlap": task_overlap,
            "subagent_tool_overlap": overlap,
            "state": state,
            "checks": checks,
        },
        notes=[
            "Subagents are isolated: each model call starts from the delegated description only.",
            "Parallel delegation is accepted only when the two task tool intervals overlap.",
            "Internal fixture tools can start at different times because each subagent uses a different model latency.",
        ],
    )
    path = save_result("subagents", result)

    print(f"result: {path}")
    print(f"usage:  {recorder.summary_line()}")
    print(f"delegations: {delegations}")
    print(f"fixture intervals: {_CALLS}")
    print(f"checks: {checks}")
    for check, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check}")


if __name__ == "__main__":
    asyncio.run(main())
