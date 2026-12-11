"""Experiment B: fault recovery under real process termination.

The parent starts a child, waits for a named fault marker, kills the process
tree with taskkill, inspects PostgreSQL, then starts a second child on the same
thread. Every actual model/tool attempt is counted in the external SQLite ledger.

Run from the spike project root:

    uv run python 02_durable_execution/b_fault_recovery.py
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
sys.path.insert(0, str(Path(__file__).resolve().parent))

from b_child import _build_agent, _state_payload
from common.evidence import RESULTS_ROOT, save_evidence, utc_now
from common.faults import spawn_child
from common.ledger import Ledger
from common.pg import open_saver, pending_writes, thread_checkpoints, thread_stats
from common.scripted_model import describe_messages

SCENARIOS = {
    "s1": {
        "label": "model_result_persisted_then_kill",
        "fault": "s1_tool_entry",
        "boundary": "模型结果已持久化后终止",
    },
    "s2": {
        "label": "tool_executing_then_kill",
        "fault": "s2_tool_mid",
        "boundary": "工具执行中终止",
    },
    "s3": {
        "label": "parallel_tools_partial_then_kill",
        "fault": "s3_tool_mid",
        "boundary": "并行工具部分完成时终止",
    },
    "s4": {
        "label": "subagent_executing_then_kill",
        "fault": "s4_sub_tool_mid",
        "boundary": "Subagent 执行中终止",
    },
    "s5": {
        "label": "parallel_subagents_partial_then_kill",
        "fault": "s5_sub_tool_mid",
        "boundary": "并行 Subagent 部分完成时终止",
    },
    "s6": {
        "label": "workspace_written_then_kill",
        "fault": "s6_tool_mid",
        "boundary": "Workspace 写入后终止",
    },
}


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"error": "child result missing"}
    return json.loads(path.read_text(encoding="utf-8"))


def _counts(ledger: Ledger) -> dict[str, dict[str, int]]:
    return ledger.summary()["by_kind"]


def _delta(before: dict[str, dict[str, int]], after: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for kind, names in after.items():
        for name, count in names.items():
            extra = count - before.get(kind, {}).get(name, 0)
            if extra:
                result.setdefault(kind, {})[name] = extra
    return result


def _pending_all(thread_id: str, checkpoints: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for checkpoint in checkpoints:
        if checkpoint["pending_writes"]:
            for write in pending_writes(thread_id, checkpoint["checkpoint_id"]):
                rows.append(
                    {
                        "checkpoint_id": checkpoint["checkpoint_id"],
                        "checkpoint_step": checkpoint["step"],
                        "checkpoint_ns": write["checkpoint_ns"],
                        "task_id": write["task_id"],
                        "channel": write["channel"],
                        "type": write["type"],
                        "bytes": write["bytes"],
                    }
                )
    return rows


async def _inspect(thread_id: str, scenario: str, ledger: Ledger) -> dict[str, Any]:
    checkpoints = thread_checkpoints(thread_id, limit=50)
    namespaces = sorted({item["checkpoint_ns"] for item in checkpoints if item["checkpoint_ns"]})
    subgraphs: list[dict[str, Any]] = []
    async with open_saver() as saver:
        reader = _build_agent(scenario, ledger, saver)
        snapshot = await reader.aget_state({"configurable": {"thread_id": thread_id}})
        state = _state_payload(snapshot)
        for namespace in namespaces:
            try:
                sub_snapshot = await reader.aget_state(
                    {"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}
                )
                subgraphs.append(
                    {
                        "namespace": namespace,
                        "message_count": len(sub_snapshot.values.get("messages") or []),
                        "messages": describe_messages(
                            sub_snapshot.values.get("messages") or [], limit=20
                        ),
                        "next": list(sub_snapshot.next or ()),
                        "checkpoint_id": (sub_snapshot.config or {})
                        .get("configurable", {})
                        .get("checkpoint_id"),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - namespace reads are evidence
                subgraphs.append({"namespace": namespace, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "state": state,
        "db": thread_stats(thread_id),
        "checkpoints": checkpoints,
        "pending_writes": _pending_all(thread_id, checkpoints),
        "namespaces": namespaces,
        "subgraph_states": subgraphs,
    }


async def run_scenario(scenario: str, spec: dict[str, str], stamp: str) -> dict[str, Any]:
    experiment = f"spike02-b-{stamp}-{scenario}"
    thread_id = experiment
    ledger = Ledger(experiment)
    work = RESULTS_ROOT / "child"
    markers = RESULTS_ROOT / "markers"
    marker = markers / f"{scenario}-{spec['fault']}.reached"
    child_result = work / f"b_{scenario}_initial.json"
    resume_result = work / f"b_{scenario}_resume.json"
    script = Path(__file__).resolve().parent / "b_child.py"

    initial = spawn_child(
        script,
        [],
        env={
            "SPIKE_SCENARIO": scenario,
            "SPIKE_PHASE": "initial",
            "SPIKE_THREAD": thread_id,
            "SPIKE_EXPERIMENT": experiment,
            "SPIKE_FAULT_POINT": spec["fault"],
            "SPIKE_MARKERS": str(markers),
            "SPIKE_ATTEMPT": scenario,
            "SPIKE_CHILD_RESULT": str(child_result),
        },
        log_path=work / f"b_{scenario}_initial.log",
        marker_path=marker,
        timeout=180,
    )
    after_kill_counts = _counts(ledger)
    after_kill = await _inspect(thread_id, scenario, ledger)
    latest = after_kill["checkpoints"][0] if after_kill["checkpoints"] else None

    resume = spawn_child(
        script,
        [],
        env={
            "SPIKE_SCENARIO": scenario,
            "SPIKE_PHASE": "resume",
            "SPIKE_THREAD": thread_id,
            "SPIKE_EXPERIMENT": experiment,
            "SPIKE_FAULT_POINT": "none",
            "SPIKE_CHILD_RESULT": str(resume_result),
        },
        log_path=work / f"b_{scenario}_resume.log",
        marker_path=None,
        timeout=180,
    )
    resumed = _read(resume_result)
    after_resume_counts = _counts(ledger)
    after_resume = await _inspect(thread_id, scenario, ledger)
    resume_delta = _delta(after_kill_counts, after_resume_counts)

    checks: dict[str, bool] = {
        "killed_not_exited_normally": initial["killed"] and initial["marker_seen"],
        "resume_completed_without_error": resume["exit_code"] == 0 and not resumed.get("error"),
        "same_thread_advanced": after_resume["db"]["checkpoints"]["rows"]
        > after_kill["db"]["checkpoints"]["rows"],
    }
    final_text = after_resume["state"].get("final_ai_text", "")
    if scenario in {"s1", "s2", "s3", "s4", "s5", "s6"}:
        checks["final_answer_present"] = bool(final_text)
    if scenario == "s1":
        checks["tool_reexecuted_once"] = resume_delta.get("tool_start", {}).get("collect_signal") == 1
        checks["no_extra_model_decision"] = resume_delta.get("model_call", {}).get("manager-model") == 1
        checks["slow_evidence_in_final"] = "SLOW-EVIDENCE-8C4" in final_text
    elif scenario == "s2":
        checks["tool_reexecuted_once"] = resume_delta.get("tool_start", {}).get("collect_signal") == 1
        checks["no_extra_model_decision"] = resume_delta.get("model_call", {}).get("manager-model") == 1
        checks["slow_evidence_in_final"] = "SLOW-EVIDENCE-8C4" in final_text
    elif scenario == "s3":
        checks["completed_tool_reused"] = resume_delta.get("tool_start", {}).get("inspect_signal") is None
        checks["slow_tool_reexecuted"] = resume_delta.get("tool_start", {}).get("collect_signal") == 1
        checks["fast_evidence_in_final"] = "FAST-EVIDENCE-31D" in final_text
        checks["slow_evidence_in_final"] = "SLOW-EVIDENCE-8C4" in final_text
    elif scenario == "s4":
        checks["subagent_checkpoint_namespace_present"] = bool(
            after_kill["namespaces"]
        )
        checks["subagent_redelegated"] = (
            resume_delta.get("model_call", {}).get("worker-slow-model") == 1
        )
        checks["subagent_tool_reexecuted"] = resume_delta.get("tool_start", {}).get(
            "collect_signal"
        ) == 1
        checks["slow_evidence_in_final"] = "SLOW-EVIDENCE-8C4" in final_text
    elif scenario == "s5":
        checks["completed_subagent_reused"] = (
            resume_delta.get("model_call", {}).get("worker-fast-model") is None
        )
        checks["slow_subagent_retried"] = resume_delta.get("model_call", {}).get(
            "worker-slow-model"
        ) in {None, 1}
        checks["fast_evidence_in_final"] = "FAST-EVIDENCE-31D" in final_text
        checks["slow_evidence_in_final"] = "SLOW-EVIDENCE-8C4" in final_text
    elif scenario == "s6":
        files = after_resume["state"].get("files", {})
        brief = files.get("/workspace/brief.md") or {}
        checks["workspace_file_persisted"] = bool(brief.get("contains_brief_token"))
        checks["tool_reexecuted_once"] = resume_delta.get("tool_start", {}).get("collect_signal") == 1
        checks["brief_token_in_final"] = "WORKSPACE-BRIEF-6B2" in final_text

    return {
        "scenario": scenario,
        "boundary": spec["boundary"],
        "label": spec["label"],
        "fault_point": spec["fault"],
        "thread_id": thread_id,
        "initial_child": initial,
        "initial_child_result": _read(child_result),
        "resume_child": resume,
        "resume_child_result": resumed,
        "last_successful_checkpoint_before_resume": latest,
        "recovery_start_checkpoint": latest["checkpoint_id"] if latest else None,
        "checkpoint_namespaces_before_resume": after_kill["namespaces"],
        "subgraph_states_before_resume": after_kill["subgraph_states"],
        "pending_writes_before_resume": after_kill["pending_writes"],
        "state_before_resume": after_kill["state"],
        "ledger_after_kill": {"counts": after_kill_counts},
        "resume_execution_delta": resume_delta,
        "ledger_after_resume": {"counts": after_resume_counts},
        "state_after_resume": after_resume["state"],
        "checkpoints_after_resume": after_resume["checkpoints"],
        "pending_writes_after_resume": after_resume["pending_writes"],
        "subgraph_states_after_resume": after_resume["subgraph_states"],
        "checks": checks,
    }


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    results = {}
    for scenario, spec in SCENARIOS.items():
        print(f"running {scenario}: {spec['boundary']}")
        results[scenario] = await run_scenario(scenario, spec, stamp)
        passed = sum(1 for value in results[scenario]["checks"].values() if value)
        total = len(results[scenario]["checks"])
        print(f"  {passed}/{total} checks passed")
        for name, value in results[scenario]["checks"].items():
            print(f"    [{'PASS' if value else 'FAIL'}] {name}")

    payload = {
        "experiment": "B: fault recovery under real process termination",
        "generated_at": utc_now(),
        "run_stamp": stamp,
        "method": (
            "Parent waits for a marker file written at the fault point, kills the child "
            "process tree with taskkill /T /F, inspects PostgreSQL, then starts a new child "
            "on the same thread with no fault point."
        ),
        "scenarios": results,
        "matrix": [
            {
                "scenario": item["scenario"],
                "boundary": item["boundary"],
                "recovery_granularity": item["last_successful_checkpoint_before_resume"],
                "resume_execution_delta": item["resume_execution_delta"],
                "checks": item["checks"],
            }
            for item in results.values()
        ],
    }
    path = save_evidence("b_fault_recovery", payload)
    print(f"evidence: {path}")


if __name__ == "__main__":
    asyncio.run(main())
