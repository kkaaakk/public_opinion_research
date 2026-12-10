"""Experiment C: native Skills discovery and progressive disclosure.

Run from the spike project root:

    uv run python 01_native_harness/skills.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import SPIKE_ROOT, create_model
from common.recording import EventRecorder, save_result, state_evidence
from deepagents import create_deep_agent
from deepagents.backends.utils import create_file_data
from langgraph.checkpoint.memory import InMemorySaver

SKILL_DIR = SPIKE_ROOT / "fixtures" / "skills" / "public-opinion-triage"
SKILL_PATH = "/skills/public-opinion-triage/SKILL.md"
REFERENCE_PATH = "/skills/public-opinion-triage/references/escalation-matrix.md"
DESCRIPTION_PROBE = "对舆情事件进行分级研判"
BODY_PROBE = "SKILL-BODY-MARKER-552"
CODE = "ESCALATION-CODE-OWL-42"

CASE = (
    "过去 24 小时某品牌电池回收问题共有约 10,000 条讨论，负面声量占比 28%，"
    "其中两条谣言已被平台核实，官方尚未回应。"
)


def _skill_files() -> dict:
    return {
        SKILL_PATH: create_file_data((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")),
        REFERENCE_PATH: create_file_data(
            (SKILL_DIR / "references" / "escalation-matrix.md").read_text(encoding="utf-8")
        ),
    }


def _first_model_call(recorder: EventRecorder, agent_name: str) -> dict | None:
    return next(
        (
            event
            for event in recorder.events
            if event["event"] == "on_chat_model_start" and event.get("agent") == agent_name
        ),
        None,
    )


def _read_paths(recorder: EventRecorder, agent_name: str) -> list[str]:
    paths: list[str] = []
    for event in recorder.events:
        if (
            event["event"] == "on_tool_start"
            and event.get("name") == "read_file"
            and event.get("agent") == agent_name
        ):
            arguments = str(event.get("input", ""))
            for path in (SKILL_PATH, REFERENCE_PATH):
                if path in arguments:
                    paths.append(path)
    return paths


async def _main_only_run(model) -> tuple[dict, EventRecorder, dict]:
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are a public-opinion risk analyst.",
        skills=["/skills/"],
        checkpointer=InMemorySaver(),
        name="spike-skills",
    )
    thread_id = f"spike-c-main-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder(
        "skills_main",
        probes=[DESCRIPTION_PROBE, BODY_PROBE, CODE, SKILL_PATH],
    )
    await recorder.stream(
        agent,
        {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "请使用 public-opinion-triage Skill 对以下案例做分级研判，"
                        f"给出等级和结论码。\n\n案例：{CASE}"
                    ),
                }
            ],
            "files": _skill_files(),
        },
        config,
    )
    state = state_evidence(agent.get_state(config).values)
    first = _first_model_call(recorder, "spike-skills") or {}
    probes = first.get("probe_hits", {})
    reads = _read_paths(recorder, "spike-skills")
    checks = {
        "skill_metadata_in_system_prompt": probes.get(DESCRIPTION_PROBE) is True
        and probes.get(SKILL_PATH) is True,
        "skill_body_not_eagerly_loaded": probes.get(BODY_PROBE) is False,
        "reference_not_eagerly_loaded": probes.get(CODE) is False,
        "skill_body_read_on_demand": SKILL_PATH in reads,
        "reference_read_after_skill": REFERENCE_PATH in reads,
        "final_answer_uses_reference_code": CODE in state["final_ai_text"]
        and "等级 3" in state["final_ai_text"],
        "skills_metadata_in_state": any(
            item.get("name") == "public-opinion-triage"
            for item in (state.get("skills_metadata") or [])
        ),
    }
    evidence = {
        "thread_id": thread_id,
        "first_model_call": first,
        "read_paths": reads,
        "state": state,
        "checks": checks,
    }
    return evidence, recorder, checks


async def _subagent_run(model) -> tuple[dict, EventRecorder, dict]:
    subagents = [
        {
            "name": "triage-specialist",
            "description": "Applies the team's public-opinion triage skill to one case.",
            "system_prompt": "You are a triage specialist. Use any available skill when asked.",
            "tools": [],
            "skills": ["/skills/"],
        }
    ]
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt=(
            "You are a research manager. Delegate specialist work with the task tool. "
            "Do not list or read files yourself; delegate immediately."
        ),
        subagents=subagents,
        checkpointer=InMemorySaver(),
        name="spike-skills-manager",
    )
    thread_id = f"spike-c-sub-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    recorder = EventRecorder(
        "skills_subagent",
        probes=[DESCRIPTION_PROBE, BODY_PROBE, CODE, SKILL_PATH],
    )
    await recorder.stream(
        agent,
        {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Delegate the following case to triage-specialist. Tell it to use "
                        "its available skill and return the level and conclusion code.\n\n"
                        f"Case: {CASE}"
                    ),
                }
            ],
            "files": _skill_files(),
        },
        config,
    )
    state = state_evidence(agent.get_state(config).values)
    parent_first = _first_model_call(recorder, "spike-skills-manager") or {}
    child_first = _first_model_call(recorder, "triage-specialist") or {}
    parent_probes = parent_first.get("probe_hits", {})
    child_probes = child_first.get("probe_hits", {})
    reads = _read_paths(recorder, "triage-specialist")
    checks = {
        "parent_does_not_see_skill": parent_probes.get(DESCRIPTION_PROBE) is False
        and parent_probes.get(SKILL_PATH) is False,
        "subagent_sees_own_skill": child_probes.get(DESCRIPTION_PROBE) is True
        and child_probes.get(SKILL_PATH) is True,
        "subagent_skill_body_not_eager": child_probes.get(BODY_PROBE) is False,
        "subagent_reads_skill_and_reference": SKILL_PATH in reads and REFERENCE_PATH in reads,
        "final_answer_uses_reference_code": CODE in state["final_ai_text"],
    }
    evidence = {
        "thread_id": thread_id,
        "parent_first_model_call": parent_first,
        "subagent_first_model_call": child_first,
        "subagent_read_paths": reads,
        "state": state,
        "checks": checks,
    }
    return evidence, recorder, checks


async def main() -> None:
    model = create_model(max_tokens=2048)
    main_evidence, main_recorder, main_checks = await _main_only_run(model)
    sub_evidence, sub_recorder, sub_checks = await _subagent_run(model)
    checks = {**{f"main::{key}": value for key, value in main_checks.items()},
              **{f"subagent::{key}": value for key, value in sub_checks.items()}}
    result = main_recorder.export(
        {
            "fixture_skill": {
                "path": SKILL_PATH,
                "reference_path": REFERENCE_PATH,
                "description_probe": DESCRIPTION_PROBE,
                "body_probe": BODY_PROBE,
                "code": CODE,
            },
            "main_run": main_evidence,
            "subagent_run": sub_evidence,
            "subagent_usage": sub_recorder.usage,
            "checks": checks,
        },
        notes=[
            "The initial model request carries skill metadata only; full files are read with read_file.",
            "The parent agent has no skills; the subagent declares its own skill source.",
        ],
    )
    # Attach the subagent run's own events for auditable progressive disclosure.
    result["events"] = main_recorder.events + sub_recorder.events
    path = save_result("skills", result)

    print(f"result: {path}")
    print(f"usage:  {main_recorder.summary_line()} (+ subagent run {sub_recorder.summary_line()})")
    for check, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check}")


if __name__ == "__main__":
    asyncio.run(main())
