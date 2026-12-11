"""Experiment D4: HITL interrupts and native filesystem permissions.

The HITL approval/rejection runs in separate Python processes against
PostgreSQL. Permission deny and permission-driven interrupt modes run in-process.

Run from the spike project root:

    uv run python 02_durable_execution/d4_hitl_permissions.py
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

from common.evidence import RESULTS_ROOT, save_evidence, utc_now
from common.faults import spawn_child
from common.ledger import Ledger
from common.pg import open_saver, reset_threads, thread_stats
from common.scripted_model import ScriptedChatModel, ai_message, tool_message_names
from deepagents import FilesystemPermission, create_deep_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

HITL_TOKEN = "HITL-PUBLISH-3D9"
PRIVATE_TOKEN = "PRIVATE-TOKEN-9E2"


def _write_child(payload: dict[str, Any]) -> None:
    path = Path(os.environ["SPIKE_CHILD_RESULT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _final_text(snapshot: Any) -> str:
    for message in reversed(snapshot.values.get("messages") or []):
        if isinstance(message, AIMessage) and message.content:
            return str(message.content)
    return ""


def _interrupt_payload(value: Any) -> Any:
    if not value:
        return None
    return [
        {"id": getattr(item, "id", None), "value": getattr(item, "value", None)}
        for item in value
    ]


def _state_payload(snapshot: Any) -> dict[str, Any]:
    values = snapshot.values or {}
    return {
        "message_count": len(values.get("messages") or []),
        "messages": [
            {
                "type": type(message).__name__,
                "name": getattr(message, "name", None),
                "preview": str(message.content)[:260],
                "tool_call_id": getattr(message, "tool_call_id", None),
            }
            for message in (values.get("messages") or [])[-8:]
        ],
        "files": sorted((values.get("files") or {}).keys()),
        "final_text": _final_text(snapshot),
        "next": list(snapshot.next or ()),
        "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id"),
    }


def _build_hitl_agent(saver: Any, ledger: Ledger):
    @tool
    def publish_report(topic: str) -> str:
        """Publish a report after approval."""

        ledger.record("publish_executed", "publish_report", {"topic": topic})
        return f"REPORT PUBLISHED: {HITL_TOKEN}"

    def responder(messages):
        tool_messages = [message for message in messages if isinstance(message, ToolMessage)]
        if not tool_messages:
            return ai_message(tool_calls=[{"name": "publish_report", "args": {"topic": "EV battery"}}])
        if HITL_TOKEN in str(tool_messages[-1].content):
            return ai_message(f"hitl final: {HITL_TOKEN}")
        return ai_message("hitl final: publication rejected by reviewer")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="hitl-model")
    return create_deep_agent(
        model=model,
        tools=[publish_report],
        system_prompt="You are a HITL probe. Call publish_report once.",
        interrupt_on={"publish_report": True},
        checkpointer=saver,
        name="spike02-hitl",
    )


async def run_hitl_child(phase: str, thread_id: str, experiment: str, decision: str) -> None:
    ledger = Ledger(experiment)
    async with open_saver() as saver:
        agent = _build_hitl_agent(saver, ledger)
        config = {"configurable": {"thread_id": thread_id}}
        if phase == "initial":
            result = await agent.ainvoke(
                {"messages": [{"role": "user", "content": "publish the report"}]},
                config,
                durability="sync",
            )
            snapshot = await agent.aget_state(config)
            _write_child(
                {
                    "phase": phase,
                    "thread_id": thread_id,
                    "pid": os.getpid(),
                    "interrupt": result.get("__interrupt__"),
                    "ledger": ledger.summary(),
                    "state": _state_payload(snapshot),
                }
            )
        else:
            payload: dict[str, Any] = {"type": decision}
            if decision == "reject":
                payload["message"] = "rejected by reviewer"
            await agent.ainvoke(
                Command(resume={"decisions": [payload]}),
                config,
                durability="sync",
            )
            snapshot = await agent.aget_state(config)
            _write_child(
                {
                    "phase": phase,
                    "decision": decision,
                    "thread_id": thread_id,
                    "pid": os.getpid(),
                    "ledger": ledger.summary(),
                    "state": _state_payload(snapshot),
                }
            )


async def permission_deny_run() -> dict[str, Any]:
    def responder(messages):
        names = tool_message_names(messages)
        if not names:
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"file_path": "/secrets/leak.md", "content": "LEAK"},
                    }
                ]
            )
        if names.count("write_file") == 1:
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"file_path": "/workspace/ok.md", "content": "OK"},
                    }
                ]
            )
        return ai_message("permission deny final")

    model = ScriptedChatModel(responder=responder, ledger_name="permission-model")
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are a permission deny probe.",
        permissions=[
            FilesystemPermission(operations=["write"], paths=["/secrets/**"], mode="deny")
        ],
        checkpointer=InMemorySaver(),
        name="spike02-permission-deny",
    )
    config = {"configurable": {"thread_id": f"perm-deny-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "write both files"}]}, config)
    snapshot = await agent.aget_state(config)
    values = snapshot.values
    return {
        "files": sorted((values.get("files") or {}).keys()),
        "messages": [
            {"name": getattr(message, "name", None), "preview": str(message.content)[:260]}
            for message in values.get("messages") or []
            if isinstance(message, ToolMessage)
        ],
        "state": _state_payload(snapshot),
    }


async def permission_interrupt_run(decision: str) -> dict[str, Any]:
    def responder(messages):
        names = tool_message_names(messages)
        if "write_file" not in names:
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/private/secret.md",
                            "content": f"PRIVATE {PRIVATE_TOKEN}",
                        },
                    }
                ]
            )
        if "read_file" not in names:
            return ai_message(
                tool_calls=[
                    {"name": "read_file", "args": {"file_path": "/workspace/private/secret.md"}}
                ]
            )
        tool_messages = [message for message in messages if isinstance(message, ToolMessage)]
        if tool_messages and PRIVATE_TOKEN in str(tool_messages[-1].content):
            return ai_message(f"private read final: {PRIVATE_TOKEN}")
        return ai_message("private read final: denied by reviewer")

    model = ScriptedChatModel(responder=responder, ledger_name="permission-interrupt-model")
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are a permission interrupt probe.",
        permissions=[
            FilesystemPermission(
                operations=["write"], paths=["/workspace/private/**"], mode="allow"
            ),
            FilesystemPermission(
                operations=["read"], paths=["/workspace/private/**"], mode="interrupt"
            ),
        ],
        checkpointer=InMemorySaver(),
        name="spike02-permission-interrupt",
    )
    config = {"configurable": {"thread_id": f"perm-int-{decision}-{uuid.uuid4().hex[:6]}"}}
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "write then read the private file"}]}, config
    )
    interrupted = bool(result.get("__interrupt__"))
    snapshot = await agent.aget_state(config)
    before = _state_payload(snapshot)
    resume_payload: dict[str, Any] = {"type": decision}
    if decision == "reject":
        resume_payload["message"] = "rejected by reviewer"
    await agent.ainvoke(Command(resume={"decisions": [resume_payload]}), config)
    after = _state_payload(await agent.aget_state(config))
    return {
        "decision": decision,
        "interrupted": interrupted,
        "interrupt": _interrupt_payload(result.get("__interrupt__")),
        "before": before,
        "after": after,
    }


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    reset_threads(f"spike02-d4-{stamp}")
    work = RESULTS_ROOT / "child"
    script = Path(__file__).resolve()
    hitl: dict[str, Any] = {}
    for decision in ("approve", "reject"):
        thread = f"spike02-d4-{stamp}-{decision}"
        experiment = f"{stamp}-{decision}"
        child = spawn_child(
            script,
            ["--child", "hitl", "--phase", "initial", "--thread", thread, "--experiment", experiment],
            env={"SPIKE_CHILD_RESULT": str(work / f"d4_{decision}_initial.json")},
            log_path=work / f"d4_{decision}_initial.log",
            marker_path=None,
            timeout=120,
        )
        initial = json.loads((work / f"d4_{decision}_initial.json").read_text(encoding="utf-8"))
        resume = spawn_child(
            script,
            [
                "--child",
                "hitl",
                "--phase",
                "resume",
                "--thread",
                thread,
                "--experiment",
                experiment,
                "--decision",
                decision,
            ],
            env={"SPIKE_CHILD_RESULT": str(work / f"d4_{decision}_resume.json")},
            log_path=work / f"d4_{decision}_resume.log",
            marker_path=None,
            timeout=120,
        )
        resumed = json.loads((work / f"d4_{decision}_resume.json").read_text(encoding="utf-8"))
        hitl[decision] = {
            "thread": thread,
            "initial_child": child,
            "initial": initial,
            "resume_child": resume,
            "resume": resumed,
            "checkpoint_stats": thread_stats(thread),
        }

    deny = await permission_deny_run()
    interrupt_approve = await permission_interrupt_run("approve")
    interrupt_reject = await permission_interrupt_run("reject")

    approve = hitl["approve"]
    reject = hitl["reject"]
    checks = {
        "approve_run_interrupted_in_initial_process": bool(approve["initial"]["interrupt"]),
        "approve_resume_executed_tool_once": approve["resume"]["ledger"]["by_kind"]
        .get("publish_executed", {})
        .get("publish_report")
        == 1,
        "approve_final_answer_present": HITL_TOKEN in approve["resume"]["state"]["final_text"],
        "reject_run_interrupted_in_initial_process": bool(reject["initial"]["interrupt"]),
        "reject_prevented_tool_execution": "publish_executed"
        not in reject["resume"]["ledger"]["by_kind"],
        "reject_final_does_not_claim_publication": HITL_TOKEN not in reject["resume"]["state"]["final_text"],
        "deny_blocks_secret_write": "/secrets/leak.md" not in deny["files"]
        and any("permission denied" in message["preview"] for message in deny["messages"]),
        "deny_allows_workspace_write": "/workspace/ok.md" in deny["files"],
        "permission_read_interrupt_pauses": interrupt_approve["interrupted"],
        "permission_read_approved": PRIVATE_TOKEN in interrupt_approve["after"]["final_text"],
        "permission_read_rejected": not interrupt_reject["interrupted"]
        or PRIVATE_TOKEN not in interrupt_reject["after"]["final_text"],
    }
    payload = {
        "experiment": "D4: HITL and permission boundaries",
        "generated_at": utc_now(),
        "hitl": hitl,
        "permission_deny": deny,
        "permission_interrupt_approve": interrupt_approve,
        "permission_interrupt_reject": interrupt_reject,
        "checks": checks,
        "notes": [
            "HITL approval and rejection run in separate processes against PostgreSQL.",
            "FilesystemPermission deny rules are enforced at the filesystem tool layer.",
            "Interrupt-mode permissions are converted to HumanInTheLoopMiddleware entries.",
            "No host shell backend was enabled; LocalShellBackend/LangSmithSandbox are documented only.",
        ],
    }
    path = save_evidence("d4_hitl_permissions", payload)
    print(f"evidence: {path}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", choices=["hitl"])
    parser.add_argument("--phase", default="initial")
    parser.add_argument("--thread", default="")
    parser.add_argument("--experiment", default="")
    parser.add_argument("--decision", default="approve")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.child == "hitl":
        asyncio.run(run_hitl_child(args.phase, args.thread, args.experiment, args.decision))
    else:
        asyncio.run(main())
