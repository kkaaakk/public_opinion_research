"""Experiment A: PostgreSQL checkpoint persistence across processes.

Parent mode (no arguments) orchestrates three child processes and inspects the
database directly. Child mode runs one real-model thread or one durability-mode
probe, so a Python process really exits between the initial run and the resume.

Run from the spike project root:

    uv run python 02_durable_execution/a_checkpoint_basics.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import create_model, runtime_versions
from common.evidence import save_evidence, utc_now
from common.faults import fault_point, spawn_child
from common.ledger import Ledger
from common.pg import (
    open_saver,
    pending_writes,
    reset_threads,
    safe_dsn,
    table_stats,
    thread_checkpoints,
    thread_stats,
)
from common.recording import EventRecorder, message_digest
from common.scripted_model import ScriptedChatModel, ai_message
from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

EVIDENCE_TOKEN = "CHECKPOINT-A7F3"
EXPERIMENT_PREFIX = "spike02-a"


@tool
def collect_evidence(query: str) -> str:
    """Collect one deterministic evidence record for a query."""

    return (
        f"EVIDENCE-ID={EVIDENCE_TOKEN}; source=fixture://durable/2026-12; "
        f"query={query}; detail=EV battery recycling volume rose 4% week over week."
    )


def _child_result_path() -> Path:
    return Path(os.environ["SPIKE_CHILD_RESULT"])


def _write_child_result(payload: dict[str, Any]) -> None:
    path = _child_result_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _state_evidence(values: dict[str, Any]) -> dict[str, Any]:
    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    return {
        "message_count": len(messages),
        "messages": [message_digest(message) for message in messages],
        "files": {
            path: {"chars": len(str((data or {}).get("content", "")))}
            for path, data in files.items()
        },
        "summarization_event": bool(values.get("_summarization_event")),
    }


async def run_real(phase: str, thread_id: str) -> None:
    """Run the real DeepSeek thread, then exit the process."""

    model = create_model(max_tokens=768)
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder("a_checkpoint", probes=[EVIDENCE_TOKEN])

    async with open_saver() as saver:
        agent = create_deep_agent(
            model=model,
            tools=[collect_evidence],
            system_prompt=(
                "You are a durable-execution test agent. Follow the user's steps exactly "
                "and never invent tool output."
            ),
            checkpointer=saver,
            name="spike02-checkpoint-agent",
        )
        if phase == "initial":
            payload = {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "You must call collect_evidence exactly once with "
                            "query='EV battery recycling in Shanghai'. After it returns, "
                            "answer with the exact evidence id and source."
                        ),
                    }
                ]
            }
        else:
            payload = {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "Earlier in this conversation you called collect_evidence. "
                            "Quote the exact evidence id from that earlier tool result. "
                            "Do not call any tool now."
                        ),
                    }
                ]
            }
        await recorder.stream(agent, payload, config)
        snapshot = await agent.aget_state(config)
        result = {
            "phase": phase,
            "thread_id": thread_id,
            "pid": os.getpid(),
            "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id"),
            "usage": recorder.usage,
            "event_count": len(recorder.events),
            "probe_hits_in_model_input": {
                event.get("run_id"): (event.get("probe_hits") or {}).get(EVIDENCE_TOKEN)
                for event in recorder.events
                if event["event"] == "on_chat_model_start"
            },
            "model_calls": [
                {
                    "message_count": event.get("message_count"),
                    "last_message": (event.get("messages") or [{}])[-1],
                }
                for event in recorder.events
                if event["event"] == "on_chat_model_start"
            ],
            "state": _state_evidence(snapshot.values),
        }
    _write_child_result(result)


def _durability_responder(messages):
    tool_messages = [message for message in messages if isinstance(message, ToolMessage)]
    if not tool_messages:
        return ai_message(
            tool_calls=[{"name": "slow_durability_tool", "args": {"topic": "durability"}}]
        )
    return ai_message("durability probe complete: " + str(tool_messages[-1].content)[:80])


async def run_durability(mode: str, phase: str, thread_id: str, experiment: str) -> None:
    """Kill point probe: model has produced its tool call, then the tool starts."""

    ledger = Ledger(experiment)
    model = ScriptedChatModel(responder=_durability_responder, ledger=ledger, ledger_name="durability-model")

    @tool
    def slow_durability_tool(topic: str) -> str:
        """Slow deterministic tool used to observe durability-mode recovery."""

        ledger.record("tool_start", "slow_durability_tool", {"topic": topic})
        fault_point("durability_tool_start")
        ledger.record("tool_done", "slow_durability_tool", {"topic": topic})
        return f"DURABILITY-TOOL-DONE:{topic}"

    delay = float(os.getenv("SPIKE_DELAY_SAVER", "0"))
    async with open_saver(delay=delay) as saver:
        agent = create_deep_agent(
            model=model,
            tools=[slow_durability_tool],
            system_prompt="You are a durability probe. Call the tool once, then answer.",
            checkpointer=saver,
            name="spike02-durability",
        )
        config = {"configurable": {"thread_id": thread_id}}
        payload = (
            {"messages": [HumanMessage(content="Call slow_durability_tool with topic='durability'.")]}
            if phase == "initial"
            else None
        )
        error = None
        try:
            async for _ in agent.astream_events(payload, config, version="v2", durability=mode):
                pass
        except Exception as exc:  # noqa: BLE001 - evidence records the real error
            error = f"{type(exc).__name__}: {exc}"
        _write_child_result(
            {
                "mode": mode,
                "phase": phase,
                "thread_id": thread_id,
                "pid": os.getpid(),
                "error": error,
                "ledger": ledger.summary(),
            }
        )


def _read_child_result(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"error": "child result missing"}
    return json.loads(path.read_text(encoding="utf-8"))


def _reader_agent(saver: Any):
    """A read-only graph used to decode state, including DeltaChannels."""

    model = ScriptedChatModel(responder=lambda messages: ai_message("reader"))
    return create_deep_agent(
        model=model,
        tools=[collect_evidence],
        checkpointer=saver,
        name="spike02-reader",
    )


async def _inspect_thread(reader: Any, saver: Any, thread_id: str) -> dict[str, Any]:
    """Decode the latest thread state through the graph (DeltaChannels need it)."""

    config = {"configurable": {"thread_id": thread_id}}
    checkpoint = await saver.aget_tuple(config)
    decoded: dict[str, Any] = {"exists": checkpoint is not None}
    if checkpoint is not None:
        snapshot = await reader.aget_state(config)
        values = snapshot.values or {}
        messages = list(values.get("messages") or [])
        decoded.update(
            {
                "checkpoint_id": checkpoint.config["configurable"]["checkpoint_id"],
                "checkpoint_ns": checkpoint.config["configurable"].get("checkpoint_ns", ""),
                "metadata": checkpoint.metadata,
                "message_count": len(messages),
                "messages": [message_digest(message) for message in messages],
                "usage_metadata": [
                    getattr(message, "usage_metadata", None)
                    for message in messages
                    if isinstance(message, AIMessage) and getattr(message, "usage_metadata", None)
                ],
                "tool_call_ids": [
                    call.get("id")
                    for message in messages
                    if isinstance(message, AIMessage)
                    for call in (message.tool_calls or [])
                ],
                "tool_messages": [
                    {"name": message.name, "tool_call_id": message.tool_call_id}
                    for message in messages
                    if isinstance(message, ToolMessage)
                ],
                "files": sorted((values.get("files") or {}).keys()),
                "channel_keys": sorted(values.keys()),
                "checkpoint_channel_values_keys": sorted(
                    (checkpoint.checkpoint.get("channel_values") or {}).keys()
                ),
            }
        )
    return {
        "decoded": decoded,
        "db": thread_stats(thread_id),
        "checkpoints": thread_checkpoints(thread_id, limit=20),
        "pending_writes_latest": (
            pending_writes(thread_id, checkpoint.config["configurable"]["checkpoint_id"])
            if checkpoint is not None
            else []
        ),
    }


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    prefix = f"{EXPERIMENT_PREFIX}-{stamp}-{uuid.uuid4().hex[:4]}"
    reset_threads(prefix)
    markers = Path(__file__).resolve().parents[1] / "results" / "02_durable_execution" / "markers"
    work = Path(__file__).resolve().parents[1] / "results" / "02_durable_execution" / "child"
    script = Path(__file__).resolve()
    main_thread = f"{prefix}-main"
    checks: dict[str, bool] = {}

    initial = spawn_child(
        script,
        ["--child", "real", "--phase", "initial", "--thread", main_thread],
        env={
            "SPIKE_CHILD_RESULT": str(work / "a_initial.json"),
        },
        log_path=work / "a_initial.log",
        marker_path=None,
        timeout=300,
    )
    initial_result = _read_child_result(work / "a_initial.json")
    checks["initial_run_completed"] = initial["exit_code"] == 0 and not initial_result.get("error")

    async with open_saver() as saver:
        after_initial = await _inspect_thread(_reader_agent(saver), saver, main_thread)
    checks["checkpoint_rows_written"] = after_initial["db"]["checkpoints"]["rows"] > 0
    checks["model_messages_and_tool_result_persisted"] = (
        after_initial["decoded"].get("message_count", 0) >= 4
        and any(EVIDENCE_TOKEN in str(message.get("content_preview")) for message in after_initial["decoded"].get("messages", []))
        and bool(after_initial["decoded"].get("tool_call_ids"))
    )
    checks["usage_metadata_persisted"] = bool(after_initial["decoded"].get("usage_metadata"))

    resume = spawn_child(
        script,
        ["--child", "real", "--phase", "resume", "--thread", main_thread],
        env={
            "SPIKE_CHILD_RESULT": str(work / "a_resume.json"),
        },
        log_path=work / "a_resume.log",
        marker_path=None,
        timeout=300,
    )
    resume_result = _read_child_result(work / "a_resume.json")
    checks["resume_process_completed"] = resume["exit_code"] == 0 and not resume_result.get("error")
    checks["resume_model_input_contains_prior_tool_result"] = bool(
        resume_result.get("probe_hits_in_model_input")
    ) and all(resume_result["probe_hits_in_model_input"].values())
    checks["resume_increased_message_count"] = resume_result.get("state", {}).get(
        "message_count", 0
    ) > initial_result.get("state", {}).get("message_count", 0)

    async with open_saver() as saver:
        reader = _reader_agent(saver)
        after_resume = await _inspect_thread(reader, saver, main_thread)
        isolated = await saver.aget_tuple({"configurable": {"thread_id": f"{prefix}-isolated"}})
    checks["thread_state_isolated"] = isolated is None
    checks["resume_appended_to_same_thread"] = after_resume["db"]["checkpoints"]["rows"] > after_initial[
        "db"
    ]["checkpoints"]["rows"]

    durability: dict[str, Any] = {}
    for mode in ("sync", "async", "exit"):
        experiment = f"{prefix}-durability-{mode}"
        thread_id = f"{prefix}-durability-{mode}"
        marker = markers / f"{mode}-durability_tool_start.reached"
        fault_env = {
            "SPIKE_FAULT_POINT": "durability_tool_start",
            "SPIKE_MARKERS": str(markers),
            "SPIKE_ATTEMPT": mode,
            "SPIKE_CHILD_RESULT": str(work / f"a_durability_{mode}_initial.json"),
        }
        killed = spawn_child(
            script,
            ["--child", "durability", "--mode", mode, "--phase", "initial", "--thread", thread_id, "--experiment", experiment],
            env=fault_env,
            log_path=work / f"a_durability_{mode}_initial.log",
            marker_path=marker,
            timeout=120,
        )
        initial_counts = Ledger(experiment).summary()
        async with open_saver() as saver:
            after_kill = await _inspect_thread(_reader_agent(saver), saver, thread_id)
        latest = after_kill["checkpoints"][0] if after_kill["checkpoints"] else None
        pending = (
            pending_writes(thread_id, latest["checkpoint_id"]) if latest is not None else []
        )
        resume_child = spawn_child(
            script,
            ["--child", "durability", "--mode", mode, "--phase", "resume", "--thread", thread_id, "--experiment", experiment],
            env={
                "SPIKE_CHILD_RESULT": str(work / f"a_durability_{mode}_resume.json"),
            },
            log_path=work / f"a_durability_{mode}_resume.log",
            marker_path=None,
            timeout=120,
        )
        resume_payload = _read_child_result(work / f"a_durability_{mode}_resume.json")
        final_counts = Ledger(experiment).summary()
        async with open_saver() as saver:
            after_resume_mode = await _inspect_thread(_reader_agent(saver), saver, thread_id)
        durability[mode] = {
            "child": killed,
            "resume_child": resume_child,
            "checkpoints_after_kill": after_kill["db"]["checkpoints"]["rows"],
            "latest_checkpoint_after_kill": latest,
            "pending_writes_after_kill": pending,
            "ledger_after_kill": initial_counts,
            "resume_result": resume_payload,
            "ledger_after_resume": final_counts,
            "checkpoints_after_resume": after_resume_mode["db"]["checkpoints"]["rows"],
            "messages_after_resume": after_resume_mode["decoded"].get("message_count"),
            "state_after_resume": after_resume_mode["decoded"],
        }

    def _model_calls(item: dict[str, Any], phase: str) -> int:
        return item[f"ledger_after_{phase}"]["by_kind"].get("model_call", {}).get("durability-model", 0)

    def _tool_starts(item: dict[str, Any], phase: str) -> int:
        return item[f"ledger_after_{phase}"]["by_kind"].get("tool_start", {}).get("slow_durability_tool", 0)

    sync_item = durability["sync"]
    sync_messages = sync_item.get("state_after_resume", {}).get("messages", [])
    checks["sync_checkpoint_survives_kill"] = sync_item["checkpoints_after_kill"] > 0
    checks["sync_tool_reexecuted_once"] = _tool_starts(sync_item, "resume") == 2
    checks["sync_pending_model_result_reused"] = (
        _model_calls(sync_item, "kill") == 1
        and _model_calls(sync_item, "resume") == 2
        and sum(1 for message in sync_messages if message.get("tool_calls")) == 1
        and sum(1 for message in sync_messages if message.get("type") == "tool") == 1
    )
    checks["async_checkpoint_survives_kill"] = durability["async"]["checkpoints_after_kill"] > 0
    checks["exit_mode_loses_mid_run_checkpoint"] = durability["exit"]["checkpoints_after_kill"] == 0
    checks["exit_resume_requires_new_input"] = (
        durability["exit"]["checkpoints_after_kill"] == 0
        and bool(durability["exit"]["resume_result"].get("error"))
    )

    payload = {
        "experiment": "A: PostgreSQL checkpoint persistence",
        "generated_at": utc_now(),
        "runtime": runtime_versions(),
        "postgres": {"dsn": safe_dsn(), "checkpointer": "AsyncPostgresSaver (langgraph-checkpoint-postgres 3.2.1)"},
        "thread": main_thread,
        "initial_child": initial,
        "initial_result": initial_result,
        "checkpoint_after_initial": after_initial,
        "resume_child": resume,
        "resume_result": resume_result,
        "checkpoint_after_resume": after_resume,
        "isolation": {"fresh_thread_decoded": None, "aget_tuple_is_none": isolated is None},
        "durability_modes": durability,
        "table_stats": table_stats(),
        "checks": checks,
        "notes": [
            "The real-model phases run in separate Python processes; the parent only reads PostgreSQL.",
            "Durability probes use a deterministic model so the kill point is exactly the tool entry after the model result.",
            "The fresh-thread read returns None, proving checkpoint reads are thread scoped.",
        ],
    }
    path = save_evidence("a_checkpoint", payload)
    print(f"evidence: {path}")
    print(f"thread: {main_thread}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print(f"durability checkpoints after kill: { {mode: item['checkpoints_after_kill'] for mode, item in durability.items()} }")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", choices=["real", "durability"])
    parser.add_argument("--phase", default="initial")
    parser.add_argument("--thread", default="")
    parser.add_argument("--mode", default="sync")
    parser.add_argument("--experiment", default="")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.child == "real":
        asyncio.run(run_real(args.phase, args.thread))
    elif args.child == "durability":
        asyncio.run(run_durability(args.mode, args.phase, args.thread, args.experiment))
    else:
        asyncio.run(main())
