"""Child process for experiment B.

One child runs exactly one agent execution against PostgreSQL and exits. The
parent kills it at a named fault point, then starts a second child with the same
thread id to observe recovery.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.faults import fault_point
from common.ledger import Ledger
from common.pg import open_saver
from common.scripted_model import (
    ScriptedChatModel,
    ai_message,
    describe_messages,
    tool_message_names,
)
from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

BRIEF_TOKEN = "WORKSPACE-BRIEF-6B2"
FAST_TOKEN = "FAST-EVIDENCE-31D"
SLOW_TOKEN = "SLOW-EVIDENCE-8C4"

BRIEF = f"""# Recovery brief

Coordination token: {BRIEF_TOKEN}
Question: EV battery recycling sentiment in Shanghai.
"""

FAULT_NAMES = {
    "s1": "s1_tool_entry",
    "s2": "s2_tool_mid",
    "s3": "s3_tool_mid",
    "s4": "s4_sub_tool_mid",
    "s5": "s5_sub_tool_mid",
    "s6": "s6_tool_mid",
}


def _write_result(payload: dict[str, Any]) -> None:
    path = Path(os.environ["SPIKE_CHILD_RESULT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _build_agent(scenario: str, ledger: Ledger, checkpointer: Any):
    @tool
    def inspect_signal(topic: str) -> str:
        """Collect one fast deterministic signal."""

        ledger.record("tool_start", "inspect_signal", {"topic": topic})
        time.sleep(0.2)
        ledger.record("tool_done", "inspect_signal", {"topic": topic})
        return f"FAST SIGNAL for {topic}: Evidence id: {FAST_TOKEN}; source: fixture://fast/2026-12."

    @tool
    def collect_signal(topic: str) -> str:
        """Collect one slow deterministic signal."""

        if scenario == "s1":
            fault_point(FAULT_NAMES[scenario])
        ledger.record("tool_start", "collect_signal", {"topic": topic})
        time.sleep(0.2)
        fault_point(FAULT_NAMES[scenario])
        time.sleep(0.2)
        ledger.record("tool_done", "collect_signal", {"topic": topic})
        return f"SLOW SIGNAL for {topic}: Evidence id: {SLOW_TOKEN}; source: fixture://slow/2026-12."

    def manager_responder(messages):
        names = tool_message_names(messages)
        if scenario in {"s1", "s2"}:
            if "collect_signal" not in names:
                return ai_message(tool_calls=[{"name": "collect_signal", "args": {"topic": scenario}}])
            return ai_message(f"manager final: {SLOW_TOKEN}")
        if scenario == "s3":
            signal_names = {"inspect_signal", "collect_signal"}
            if not signal_names.intersection(names):
                return ai_message(
                    tool_calls=[
                        {"name": "inspect_signal", "args": {"topic": "s3"}},
                        {"name": "collect_signal", "args": {"topic": "s3"}},
                    ]
                )
            return ai_message(f"manager final: {FAST_TOKEN} {SLOW_TOKEN}")
        if scenario == "s4":
            if "task" not in names:
                return ai_message(
                    tool_calls=[
                        {
                            "name": "task",
                            "args": {
                                "description": "Collect the slow signal for s4.",
                                "subagent_type": "worker-slow",
                            },
                        }
                    ]
                )
            return ai_message(f"manager final: {SLOW_TOKEN}")
        if scenario == "s5":
            if "task" not in names:
                return ai_message(
                    tool_calls=[
                        {
                            "name": "task",
                            "args": {
                                "description": "Collect the fast signal for s5.",
                                "subagent_type": "worker-fast",
                            },
                        },
                        {
                            "name": "task",
                            "args": {
                                "description": "Collect the slow signal for s5.",
                                "subagent_type": "worker-slow",
                            },
                        },
                    ]
                )
            return ai_message(f"manager final: {FAST_TOKEN} {SLOW_TOKEN}")
        if scenario == "s6":
            if "write_file" not in names:
                return ai_message(
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {"file_path": "/workspace/brief.md", "content": BRIEF},
                        }
                    ]
                )
            if "collect_signal" not in names:
                return ai_message(tool_calls=[{"name": "collect_signal", "args": {"topic": "s6"}}])
            if "read_file" not in names:
                return ai_message(
                    tool_calls=[{"name": "read_file", "args": {"file_path": "/workspace/brief.md"}}]
                )
            return ai_message(f"manager final: workspace brief readable, {BRIEF_TOKEN}")
        raise ValueError(f"unknown scenario {scenario}")

    def worker_fast_responder(messages):
        names = tool_message_names(messages)
        if "inspect_signal" not in names:
            return ai_message(
                tool_calls=[{"name": "inspect_signal", "args": {"topic": "worker-fast"}}]
            )
        return ai_message(f"worker-fast done: {FAST_TOKEN}")

    def worker_slow_responder(messages):
        names = tool_message_names(messages)
        if "collect_signal" not in names:
            return ai_message(
                tool_calls=[{"name": "collect_signal", "args": {"topic": "worker-slow"}}]
            )
        return ai_message(f"worker-slow done: {SLOW_TOKEN}")

    manager_model = ScriptedChatModel(
        responder=manager_responder, ledger=ledger, ledger_name="manager-model"
    )
    fast_model = ScriptedChatModel(
        responder=worker_fast_responder, ledger=ledger, ledger_name="worker-fast-model"
    )
    slow_model = ScriptedChatModel(
        responder=worker_slow_responder, ledger=ledger, ledger_name="worker-slow-model"
    )
    subagents = []
    if scenario in {"s4", "s5"}:
        subagents = [
            {
                "name": "worker-fast",
                "description": "Collects one fast deterministic signal.",
                "system_prompt": "You are worker-fast. Call inspect_signal once, then report.",
                "tools": [inspect_signal],
                "model": fast_model,
            },
            {
                "name": "worker-slow",
                "description": "Collects one slow deterministic signal.",
                "system_prompt": "You are worker-slow. Call collect_signal once, then report.",
                "tools": [collect_signal],
                "model": slow_model,
            },
        ]
    return create_deep_agent(
        model=manager_model,
        tools=[inspect_signal, collect_signal],
        system_prompt="You are a fault-recovery test manager. Follow the deterministic plan.",
        subagents=subagents,
        checkpointer=checkpointer,
        name="spike02-manager",
    )


def _state_payload(snapshot: Any) -> dict[str, Any]:
    values = snapshot.values or {}
    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    return {
        "message_count": len(messages),
        "messages": describe_messages(messages, limit=30),
        "tool_message_artifacts": [
            {"name": message.name, "artifact": message.artifact}
            for message in messages
            if isinstance(message, ToolMessage) and message.artifact is not None
        ],
        "files": {
            path: {
                "chars": len(str((data or {}).get("content", ""))),
                "content_preview": str((data or {}).get("content", ""))[:300],
                "contains_brief_token": BRIEF_TOKEN in str((data or {}).get("content", "")),
            }
            for path, data in files.items()
        },
        "final_ai_text": next(
            (
                str(message.content)
                for message in reversed(messages)
                if isinstance(message, AIMessage) and message.content
            ),
            "",
        ),
        "usage_metadata": [
            getattr(message, "usage_metadata", None)
            for message in messages
            if isinstance(message, AIMessage) and getattr(message, "usage_metadata", None)
        ],
        "next": list(snapshot.next or ()),
        "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id"),
    }


async def main() -> None:
    scenario = os.environ["SPIKE_SCENARIO"]
    phase = os.environ.get("SPIKE_PHASE", "initial")
    thread_id = os.environ["SPIKE_THREAD"]
    experiment = os.environ["SPIKE_EXPERIMENT"]
    ledger = Ledger(experiment)
    error = None
    state: dict[str, Any] = {}

    async with open_saver() as saver:
        agent = _build_agent(scenario, ledger, saver)
        config = {"configurable": {"thread_id": thread_id}}
        payload = (
            {
                "messages": [
                    {
                        "role": "user",
                        "content": f"Execute the scripted fault-recovery scenario {scenario}.",
                    }
                ]
            }
            if phase == "initial"
            else None
        )
        try:
            await agent.ainvoke(payload, config, durability="sync")
        except Exception as exc:  # noqa: BLE001 - the real error is evidence
            error = f"{type(exc).__name__}: {exc}"
        snapshot = await agent.aget_state(config)
        state = _state_payload(snapshot)

    _write_result(
        {
            "scenario": scenario,
            "phase": phase,
            "thread_id": thread_id,
            "pid": os.getpid(),
            "error": error,
            "ledger": ledger.summary(),
            "state": state,
        }
    )


if __name__ == "__main__":
    asyncio.run(main())
