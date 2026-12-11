"""Experiment C: workspace files, offloaded tool output and summarization across processes.

Phases:
  initial  — StateBackend run with large tool output, summarization, report files
  resume   — new process reads the same thread and re-reads the files
  fsbackend / fsresume — FilesystemBackend comparison on a real directory

Run from the spike project root:

    uv run python 02_durable_execution/c_workspace_persistence.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import runtime_versions
from common.evidence import RESULTS_ROOT, save_evidence, utc_now
from common.faults import spawn_child
from common.ledger import Ledger
from common.pg import open_saver, reset_threads, table_stats, thread_stats
from common.recording import EventRecorder
from common.scripted_model import ScriptedChatModel, ai_message, is_summary_request, last_tool_message
from deepagents import FilesystemMiddleware, create_deep_agent
from deepagents.backends import FilesystemBackend, StateBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

EARLY_TOKEN = "EARLY-EVIDENCE-552"
OFFLOAD_TOKEN = "OFFLOAD-EVIDENCE-9D4F"
FS_TOKEN = "FS-FILE-TOKEN-4A1"
BIG_FILE_CHARS = 100_000
REPORT_V2_CHARS = 25_000


def _bulk_report(topic: str) -> str:
    lines = [f"# Bulk archive export: {topic}", "fixture://archive/2026-12"]
    for index in range(1, 401):
        if index == 200:
            lines.append(f"row {index:03d}: EVIDENCE-ID={OFFLOAD_TOKEN}; source=fixture://archive/2026-12-07")
        else:
            lines.append(f"row {index:03d}: deterministic archival note for {topic}; no additional evidence.")
    return "\n".join(lines)


@tool
def bulk_export(topic: str) -> str:
    """Export a large deterministic archive slice for one topic."""

    return _bulk_report(topic)


@tool
def evidence_lookup(case_id: str) -> str:
    """Return one small early evidence record for a case."""

    return (
        f"EARLY RECORD for {case_id}: verified complaint cluster detected. "
        f"Evidence id: {EARLY_TOKEN}. Source: fixture://evidence/2026-12-06."
    )


def _offload_path(content: str) -> str | None:
    match = re.search(r"/large_tool_results/[A-Za-z0-9_.-]+", content)
    return match.group(0) if match else None


def _write_child(payload: dict[str, Any]) -> None:
    path = Path(os.environ["SPIKE_CHILD_RESULT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _state_payload(snapshot: Any) -> dict[str, Any]:
    values = snapshot.values or {}
    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    event = values.get("_summarization_event") or {}
    summary_message = event.get("summary_message")
    return {
        "message_count": len(messages),
        "messages": [
            {
                "type": type(message).__name__,
                "name": getattr(message, "name", None),
                "chars": len(str(message.content)),
                "preview": str(message.content)[:300],
                "tool_call_id": getattr(message, "tool_call_id", None),
            }
            for message in messages[-12:]
        ],
        "files": {
            path: {
                "chars": len(str((data or {}).get("content", ""))),
                "preview": str((data or {}).get("content", ""))[:260],
                "contains_early": EARLY_TOKEN in str((data or {}).get("content", "")),
                "contains_offload": OFFLOAD_TOKEN in str((data or {}).get("content", "")),
                "contains_summary_marker": "## Summarized at"
                in str((data or {}).get("content", "")),
            }
            for path, data in files.items()
        },
        "summarization_event": {
            "file_path": event.get("file_path"),
            "cutoff_index": event.get("cutoff_index"),
            "summary_preview": str(getattr(summary_message, "content", ""))[:400] if summary_message else None,
        }
        if event
        else None,
        "final_ai_text": next(
            (
                str(message.content)
                for message in reversed(messages)
                if isinstance(message, AIMessage) and message.content
            ),
            "",
        ),
        "next": list(snapshot.next or ()),
        "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id"),
    }


def _make_state_responder(phase: str, resume_paths: list[str]):
    def responder(messages):
        if is_summary_request(messages):
            return ai_message(
                f"SUMMARY: early evidence {EARLY_TOKEN} retained; offloaded archive and workspace report remain."
            )
        if phase == "resume":
            if isinstance(messages[-1], HumanMessage):
                calls = []
                for path in resume_paths:
                    if path.startswith(("/large_tool_results/", "/conversation_history/")):
                        calls.append(
                            {
                                "name": "grep",
                                "args": {"pattern": "EVIDENCE", "path": path},
                            }
                        )
                    else:
                        calls.append({"name": "read_file", "args": {"file_path": path}})
                return ai_message(tool_calls=calls)
            return ai_message(
                "resume verified: "
                + " | ".join(
                    f"{message.name}={str(message.content)[:80]}"
                    for message in messages
                    if isinstance(message, ToolMessage)
                )
            )
        if not any(isinstance(message, ToolMessage) for message in messages):
            return ai_message(tool_calls=[{"name": "evidence_lookup", "args": {"case_id": "EV-battery-2026-12"}}])
        last = last_tool_message(messages)
        if last is None:
            return ai_message("no tool output")
        if last.name == "evidence_lookup":
            return ai_message(tool_calls=[{"name": "bulk_export", "args": {"topic": "EV battery recycling"}}])
        if last.name == "bulk_export":
            path = _offload_path(str(last.content))
            if not path:
                return ai_message("offload path missing")
            return ai_message(tool_calls=[{"name": "read_file", "args": {"file_path": path}}])
        if last.name == "read_file":
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/report.md",
                            "content": f"# Report v1\n{EARLY_TOKEN}\n" + "A" * 2000,
                        },
                    }
                ]
            )
        if last.name == "write_file" and "report.md" in str(last.content):
            return ai_message(
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/report-final.md",
                            "content": f"# Report final\n{EARLY_TOKEN}\n{OFFLOAD_TOKEN}\n"
                            + "B" * REPORT_V2_CHARS,
                        },
                    },
                    {
                        "name": "write_file",
                        "args": {
                            "file_path": "/workspace/big.bin",
                            "content": "C" * BIG_FILE_CHARS,
                        },
                    },
                ]
            )
        if last.name == "write_file":
            return ai_message(f"manager final: workspace files written; {EARLY_TOKEN} {OFFLOAD_TOKEN}")
        return ai_message("unexpected state")

    return responder


def _make_fs_responder(phase: str):
    def responder(messages):
        if phase == "initial":
            if not any(isinstance(message, ToolMessage) for message in messages):
                return ai_message(
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {"file_path": "/workspace/fs-note.md", "content": f"FS note {FS_TOKEN}"},
                        }
                    ]
                )
            return ai_message(f"fs initial done: {FS_TOKEN}")
        if isinstance(messages[-1], HumanMessage):
            return ai_message(
                tool_calls=[{"name": "read_file", "args": {"file_path": "/workspace/fs-note.md"}}]
            )
        return ai_message(
            "fs resume: "
            + " | ".join(
                str(message.content) for message in messages if isinstance(message, ToolMessage)
            )
        )

    return responder


def _build_state_agent(saver: Any, ledger: Ledger, phase: str, resume_paths: list[str]):
    backend = StateBackend()
    model = ScriptedChatModel(
        responder=_make_state_responder(phase, resume_paths),
        ledger=ledger,
        ledger_name="state-model",
    )
    summarization = SummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("messages", 8),
        keep=("messages", 3),
        trim_tokens_to_summarize=None,
        truncate_args_settings=None,
    )
    return create_deep_agent(
        model=model,
        tools=[evidence_lookup, bulk_export],
        system_prompt="You are a workspace persistence test agent. Follow the deterministic plan.",
        backend=backend,
        middleware=[
            FilesystemMiddleware(backend=backend, tool_token_limit_before_evict=500),
            summarization,
        ],
        checkpointer=saver,
        name="spike02-workspace",
    )


def _build_fs_agent(saver: Any, ledger: Ledger, root: Path, phase: str):
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    model = ScriptedChatModel(
        responder=_make_fs_responder(phase), ledger=ledger, ledger_name="fs-model"
    )
    return create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are a filesystem backend test agent.",
        backend=backend,
        checkpointer=saver,
        name="spike02-fs",
    )


async def run_child(phase: str, thread_id: str, experiment: str, resume_paths: list[str], fs_root: str) -> None:
    ledger = Ledger(experiment)
    async with open_saver() as saver:
        if phase in {"initial", "resume"}:
            agent = _build_state_agent(saver, ledger, phase, resume_paths)
            config = {"configurable": {"thread_id": thread_id}}
            recorder = EventRecorder("c_workspace", probes=[EARLY_TOKEN, OFFLOAD_TOKEN])
            if phase == "initial":
                payload = {
                    "messages": [
                        {
                            "role": "user",
                            "content": (
                                "Follow the deterministic plan: look up early evidence, export the "
                                "large archive, read the offloaded file, then write the workspace reports."
                            ),
                        }
                    ]
                }
            else:
                payload = {
                    "messages": [
                        {
                            "role": "user",
                            "content": "After restart, read these files and report their contents: "
                            + ", ".join(resume_paths),
                        }
                    ]
                }
            await recorder.stream(agent, payload, config)
            snapshot = await agent.aget_state(config)
            state = _state_payload(snapshot)
            result = {
                "phase": phase,
                "thread_id": thread_id,
                "pid": os.getpid(),
                "usage": recorder.usage,
                "model_calls": [
                    {
                        "message_count": event.get("message_count"),
                        "summary": (event.get("probe_hits") or {}).get(EARLY_TOKEN),
                    }
                    for event in recorder.events
                    if event["event"] == "on_chat_model_start"
                ],
                "ledger": {
                    "events": ledger.events("model_call"),
                },
                "state": state,
            }
        else:
            root = Path(fs_root)
            agent = _build_fs_agent(saver, ledger, root, "initial" if phase == "fsbackend" else "fsresume")
            config = {"configurable": {"thread_id": thread_id}}
            payload = {
                "messages": [{"role": "user", "content": f"Run filesystem phase {phase}."}]
            }
            await agent.ainvoke(payload, config, durability="sync")
            snapshot = await agent.aget_state(config)
            state = _state_payload(snapshot)
            result = {
                "phase": phase,
                "thread_id": thread_id,
                "pid": os.getpid(),
                "state": state,
                "fs_root": str(root),
                "disk_files": [
                    str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
                ]
                if root.exists()
                else [],
            }
    _write_child(result)


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"error": "child result missing"}
    return json.loads(path.read_text(encoding="utf-8"))


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    prefix = f"spike02-c-{stamp}"
    reset_threads(prefix)
    work = RESULTS_ROOT / "child"
    markers = RESULTS_ROOT / "markers"
    script = Path(__file__).resolve()
    thread = f"{prefix}-state"
    fs_thread = f"{prefix}-fs"
    fs_root = RESULTS_ROOT / "fsbackend" / stamp

    initial = spawn_child(
        script,
        ["--child", "initial", "--thread", thread, "--experiment", prefix],
        env={
            "SPIKE_CHILD_RESULT": str(work / "c_initial.json"),
        },
        log_path=work / "c_initial.log",
        marker_path=None,
        timeout=240,
    )
    initial_result = _read(work / "c_initial.json")
    stats_after_initial = thread_stats(thread)
    files = initial_result.get("state", {}).get("files", {})
    offload_path = next((path for path in files if path.startswith("/large_tool_results/")), None)
    history_path = next((path for path in files if path.startswith("/conversation_history/")), None)
    resume_paths = [path for path in (offload_path, history_path, "/workspace/report-final.md") if path]

    resume = spawn_child(
        script,
        ["--child", "resume", "--thread", thread, "--experiment", prefix, "--paths", json.dumps(resume_paths)],
        env={
            "SPIKE_CHILD_RESULT": str(work / "c_resume.json"),
        },
        log_path=work / "c_resume.log",
        marker_path=None,
        timeout=240,
    )
    resume_result = _read(work / "c_resume.json")
    stats_after_resume = thread_stats(thread)

    fs_initial = spawn_child(
        script,
        ["--child", "fsbackend", "--thread", fs_thread, "--experiment", prefix, "--fsroot", str(fs_root)],
        env={
            "SPIKE_CHILD_RESULT": str(work / "c_fs_initial.json"),
        },
        log_path=work / "c_fs_initial.log",
        marker_path=None,
        timeout=120,
    )
    fs_initial_result = _read(work / "c_fs_initial.json")
    fs_resume = spawn_child(
        script,
        ["--child", "fsresume", "--thread", fs_thread, "--experiment", prefix, "--fsroot", str(fs_root)],
        env={
            "SPIKE_CHILD_RESULT": str(work / "c_fs_resume.json"),
        },
        log_path=work / "c_fs_resume.log",
        marker_path=None,
        timeout=120,
    )
    fs_resume_result = _read(work / "c_fs_resume.json")
    stats_fs = thread_stats(fs_thread)

    state = initial_result.get("state", {})
    resumed_state = resume_result.get("state", {})
    resumed_previews = json.dumps(resumed_state, ensure_ascii=False)
    checks = {
        "initial_completed": initial["exit_code"] == 0,
        "offload_file_persisted": bool(offload_path)
        and bool((files.get(offload_path) or {}).get("contains_offload")),
        "history_file_persisted": bool(history_path)
        and bool((files.get(history_path) or {}).get("contains_summary_marker")),
        "summarization_event_recorded": bool(state.get("summarization_event")),
        "raw_messages_retained": state.get("message_count", 0) > 8,
        "resume_read_offload_after_restart": bool(offload_path) and OFFLOAD_TOKEN in resumed_previews,
        "resume_read_history_after_restart": bool(history_path) and EARLY_TOKEN in resumed_previews,
        "resume_read_workspace_after_restart": "/workspace/report-final.md"
        in (resumed_state.get("files") or {})
        and "Report final" in resumed_previews,
        "resume_completed": resume["exit_code"] == 0,
        "fs_backend_disk_file_exists": any(
            "fs-note.md" in path for path in fs_initial_result.get("disk_files", [])
        ),
        "fs_backend_bypasses_state_files": not fs_initial_result.get("state", {}).get("files"),
        "fs_resume_read_disk_file": FS_TOKEN in json.dumps(fs_resume_result, ensure_ascii=False),
        "state_storage_growth_observed": stats_after_resume["blobs"]["rows"] > 0
        and stats_after_resume["writes"]["rows"] > stats_after_initial["writes"]["rows"],
    }

    payload = {
        "experiment": "C: workspace and persistence storage",
        "generated_at": utc_now(),
        "runtime": runtime_versions(),
        "thread": thread,
        "fs_thread": fs_thread,
        "initial_child": initial,
        "initial": initial_result,
        "resume_child": resume,
        "resume": resume_result,
        "storage": {
            "files": files,
            "state_after_initial": stats_after_initial,
            "state_after_resume": stats_after_resume,
            "fs_thread": stats_fs,
            "tables": table_stats(),
            "sizes": {
                "report_md": (files.get("/workspace/report.md") or {}).get("chars"),
                "report_final_md": (files.get("/workspace/report-final.md") or {}).get("chars"),
                "big_bin": (files.get("/workspace/big.bin") or {}).get("chars"),
                "offload": (files.get(offload_path) or {}).get("chars") if offload_path else None,
                "history": (files.get(history_path) or {}).get("chars") if history_path else None,
            },
        },
        "filesystem_backend": {
            "root": str(fs_root),
            "initial_child": fs_initial,
            "initial": fs_initial_result,
            "resume_child": fs_resume,
            "resume": fs_resume_result,
        },
        "checks": checks,
        "notes": [
            "StateBackend files live in the LangGraph files channel and are read from PostgreSQL after restart.",
            "FilesystemBackend writes a real host directory; its file content is not part of checkpoint state.",
            "The summarization middleware archives original messages under /conversation_history/.",
            "Storage numbers are PostgreSQL row sizes, not a stress test.",
        ],
    }
    path = save_evidence("c_workspace", payload)
    print(f"evidence: {path}")
    print(f"thread: {thread}")
    print(f"files: {sorted(files)}")
    print(f"offload: {offload_path} history: {history_path}")
    print(f"storage after initial: {json.dumps(stats_after_initial)}")
    print(f"storage after resume:  {json.dumps(stats_after_resume)}")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", choices=["initial", "resume", "fsbackend", "fsresume"])
    parser.add_argument("--thread", default="")
    parser.add_argument("--experiment", default="")
    parser.add_argument("--paths", default="[]")
    parser.add_argument("--fsroot", default="")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.child:
        asyncio.run(
            run_child(
                args.child,
                args.thread,
                args.experiment,
                json.loads(args.paths),
                args.fsroot,
            )
        )
    else:
        asyncio.run(main())
