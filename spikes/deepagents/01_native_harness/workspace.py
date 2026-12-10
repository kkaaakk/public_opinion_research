"""Experiment B: workspace storage, sharing and thread isolation.

Run from the spike project root:

    uv run python 01_native_harness/workspace.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import create_model
from common.recording import EventRecorder, save_result, state_evidence
from deepagents import create_deep_agent
from langgraph.checkpoint.memory import InMemorySaver

BRIEF_TOKEN = "BRIEF-TOKEN-118"
RESULT_A_TOKEN = "RESULT-A-7C2"
RESULT_B_TOKEN = "RESULT-B-4Q9"

BRIEF = f"""# Research brief

Question: How is EV battery recycling discussed in Shanghai this week?

Coordination token: {BRIEF_TOKEN}
"""


def _tool_events(recorder: EventRecorder, name: str) -> list[dict]:
    return [
        event
        for event in recorder.events
        if event["event"].startswith("on_tool") and event.get("name") == name
    ]


async def main() -> None:
    model = create_model(max_tokens=2048)
    subagents = [
        {
            "name": "reader-a",
            "description": "Reads /workspace/brief.md and writes the A-side result file.",
            "system_prompt": (
                "You are reader-a. Call read_file on /workspace/brief.md. Then call "
                f"write_file to create /workspace/result-a.md containing exactly the line "
                f"'{RESULT_A_TOKEN}' plus the brief token you read. Do not create other "
                "files. Return the result token."
            ),
            "tools": [],
        },
        {
            "name": "reader-b",
            "description": "Reads /workspace/brief.md and writes the B-side result file.",
            "system_prompt": (
                "You are reader-b. Call read_file on /workspace/brief.md. Then call "
                f"write_file to create /workspace/result-b.md containing exactly the line "
                f"'{RESULT_B_TOKEN}' plus the brief token you read. Do not create other "
                "files. Return the result token."
            ),
            "tools": [],
        },
    ]
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt=(
            "You are a workspace coordinator. Follow the user's numbered steps in order. "
            "Write the brief first, then delegate both reader tasks in one assistant "
            "message, then read both result files before answering."
        ),
        subagents=subagents,
        checkpointer=InMemorySaver(),
        name="spike-workspace",
    )

    thread_id = f"spike-b-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder(
        "workspace",
        probes=[BRIEF_TOKEN, RESULT_A_TOKEN, RESULT_B_TOKEN],
    )
    user_task = (
        "Follow these steps exactly:\n"
        f"1. Call write_file to create /workspace/brief.md with this exact content:\n{BRIEF}\n"
        "2. Call the task tool twice in the SAME assistant message: once for reader-a "
        "and once for reader-b. Tell each reader to read /workspace/brief.md and write "
        "its required result file.\n"
        "3. After both task calls return, call read_file on /workspace/result-a.md and "
        "/workspace/result-b.md.\n"
        "4. Answer with both result tokens and the brief token.\n"
        "Do not skip any step."
    )
    await recorder.stream(agent, {"messages": [{"role": "user", "content": user_task}]}, config)
    snapshot = agent.get_state(config)
    state = state_evidence(snapshot.values)

    # Second thread: the default StateBackend is thread-scoped, so the workspace
    # written above must be invisible here.
    thread2 = f"spike-b-isolated-{uuid.uuid4().hex[:8]}"
    config2 = {"configurable": {"thread_id": thread2}}
    recorder2 = EventRecorder("workspace_thread2", probes=[BRIEF_TOKEN])
    await recorder2.stream(
        agent,
        {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Use ls with path /workspace. Report whether any files exist. "
                        "Do not create files."
                    ),
                }
            ]
        },
        config2,
    )
    snapshot2 = agent.get_state(config2)
    state2 = state_evidence(snapshot2.values)

    files = snapshot.values.get("files") or {}
    files2 = snapshot2.values.get("files") or {}
    read_events = _tool_events(recorder, "read_file")
    write_events = _tool_events(recorder, "write_file")
    ls_events_thread2 = _tool_events(recorder2, "ls")

    checks = {
        "main_wrote_brief_to_state": BRIEF_TOKEN in (files.get("/workspace/brief.md") or {}).get("content", ""),
        "subagents_read_shared_brief": any(
            event.get("agent") == "reader-a" and event["event"] == "on_tool_end" for event in read_events
        )
        and any(
            event.get("agent") == "reader-b" and event["event"] == "on_tool_end" for event in read_events
        ),
        "subagent_writes_visible_in_parent_state": RESULT_A_TOKEN
        in (files.get("/workspace/result-a.md") or {}).get("content", "")
        and RESULT_B_TOKEN in (files.get("/workspace/result-b.md") or {}).get("content", ""),
        "main_read_both_results": sum(
            1 for event in read_events if event["event"] == "on_tool_end" and event.get("agent") == "spike-workspace"
        )
        >= 2,
        "second_thread_workspace_empty": not files2,
        "second_thread_ls_reports_empty": any(
            "No files found" in str(event.get("output", "")) for event in ls_events_thread2
        ),
    }
    result = recorder.export(
        {
            "thread_id": thread_id,
            "thread2_id": thread2,
            "initial_brief": BRIEF,
            "state": state,
            "state_thread2": state2,
            "read_file_events": read_events,
            "write_file_events": write_events,
            "thread2_ls_events": ls_events_thread2,
            "thread2_usage": recorder2.usage,
            "checks": checks,
        },
        notes=[
            "Default backend is StateBackend: files live in the LangGraph `files` channel.",
            "Thread 2 uses the same compiled agent and backend instance, but a different thread id.",
        ],
    )
    path = save_result("workspace", result)

    print(f"result: {path}")
    print(f"usage:  {recorder.summary_line()} (+ thread2 {recorder2.summary_line()})")
    print(f"state files: {sorted(files)}")
    print(f"thread2 files: {sorted(files2)}")
    for check, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check}")


if __name__ == "__main__":
    asyncio.run(main())
