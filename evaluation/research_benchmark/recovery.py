"""Experiment 02: force-kill a real Executor at observed v9 Journal boundaries."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections import Counter
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from sqlalchemy import text

from evaluation.research_benchmark.common import (
    ROOT,
    Records,
    arguments,
    database,
    environment,
    error_type,
    now,
)
from open_deep_research.budget import TOKEN_FIELDS, BudgetManager
from open_deep_research.web.durable import RunClient
from open_deep_research.web.run_data import digest, lifecycle_id, loads
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.transactions import report_delivery_committed

CASES = ("A", "B1", "B2", "C", "D", "E", "F1", "F2", "F3")
ROLES = {"public_signal", "internal_knowledge"}
MODEL_STEP = "_model_call_step"
POLL_SECONDS = 0.05


class BoundaryError(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise BoundaryError(message)


class ExecutorProcess:
    def __init__(self, directory, phase, case, executor_id):
        self.directory = directory
        self.phase = phase
        self.ready_file = directory / f"{phase}-ready.json"
        self.nonce = uuid4().hex
        self.started = monotonic()
        self.started_utc = now()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.endswith(("_API_KEY", "_TOKEN", "_SECRET"))
        }
        with (directory / f"{phase}.log").open("wb") as log:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "evaluation.research_benchmark.recovery_worker",
                    str(directory),
                    phase,
                    case,
                    executor_id,
                    self.nonce,
                ],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

    def wait(self, check, milestone, timeout=65):
        end = monotonic() + timeout
        while monotonic() < end:
            result = check()
            if result:
                return result
            if self.process.poll() is not None:
                raise BoundaryError(
                    f"{self.phase} Executor exited while waiting for {milestone}"
                )
            sleep(POLL_SECONDS)
        raise BoundaryError(f"{self.phase} timeout waiting for {milestone}")

    def pid(self):
        ready = json.loads(self.ready_file.read_text(encoding="utf-8"))
        require(ready["nonce"] == self.nonce, "Executor nonce mismatch")
        require(
            self.process.pid in (ready["pid"], ready["parent_pid"]),
            "Ready marker did not belong to the launched process",
        )
        return ready["pid"]

    def ready(self):
        self.wait(self.ready_file.exists, "Executor readiness")
        return self.pid()

    def hard_kill(self):
        require(
            self.process.poll() is None,
            "Executor exited before the forced interruption",
        )
        # Windows venv launchers can be redirectors. The nonce and parent PID
        # bind the ready marker to the actual interpreter in this subprocess.
        os.kill(self.pid(), signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        code = self.process.wait(timeout=12)
        require(code != 0, "Expected an abnormal Executor exit")
        return code

    def close(self):
        if self.process.poll() is not None:
            return
        (self.directory / f"{self.phase}-stop").touch()
        try:
            self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            if self.ready_file.exists():
                self.hard_kill()
            else:
                self.process.kill()
                self.process.wait(timeout=10)


def journal(client, run_id):
    results = []
    for step in client.client.list_workflow_steps(run_id):
        output = step["output"]
        name = step["function_name"]
        row = {
            "id": step["function_id"],
            "name": name,
            "success": step["error"] is None,
            "output_digest": digest(output),
        }
        if name == "por.manager_tool" and isinstance(output, dict):
            row.update(tool=output.get("tool_name"), call_id=output.get("tool_call_id"))
            if output.get("artifact") is not None:
                row["artifact_id"] = output["artifact"].get("id")
        results.append(row)
    return results


def model_steps(steps):
    return [step for step in steps if step["name"] == MODEL_STEP]


def specialist_steps(steps):
    return {
        step["tool"]: step
        for step in steps
        if step.get("tool") in ROLES and step.get("artifact_id") and step["success"]
    }


def state(client, run_id):
    root = client.native(run_id)
    lifecycle = client.native(lifecycle_id(run_id))
    with domain_engine().connect() as db:
        params = {"r": run_id}
        query = db.execute(
            text(
                "SELECT id,stage_id,status,usage FROM por_domain.model_attempts WHERE run_id=:r ORDER BY id"
            ),
            params,
        ).mappings()
        models = {
            row["id"]: {
                "stage": row["stage_id"].split(":")[1],
                "status": row["status"],
                "usage": loads(row["usage"]) if row["usage"] is not None else None,
            }
            for row in query
        }
        tools = {
            row["id"]: {k: row[k] for k in ("name", "search", "internal", "status")}
            for row in db.execute(
                text(
                    "SELECT id,name,search,internal,status FROM por_domain.tool_calls WHERE run_id=:r ORDER BY id"
                ),
                params,
            ).mappings()
        }
        memory = list(
            db.execute(
                text(
                    "SELECT ref FROM por_domain.agent_memory WHERE run_id=:r ORDER BY ref"
                ),
                params,
            ).scalars()
        )
        report_message = report_delivery_committed(db, run_id)
        usage = BudgetManager.get_usage(db, run_id)
    return {
        "native": root.status,
        "native_attempts": root.recovery_attempts,
        "lifecycle_native": lifecycle.status,
        "lifecycle_attempts": lifecycle.recovery_attempts,
        "root_steps": journal(client, run_id),
        "lifecycle_steps": journal(client, lifecycle_id(run_id)),
        "model_receipts": models,
        "tool_receipts": tools,
        "memory_refs": memory,
        "report_message": report_message,
        "report_event": bool(client.client.get_event(run_id, "report", 0)),
        "lifecycle_outcome": client.client.get_event(
            lifecycle_id(run_id), "outcome", 0
        ),
        "usage": usage,
    }


def surface(client, run_id, owner):
    return client.get(run_id, owner)


def approve(client, run_id, owner, view):
    client.approve(run_id, owner, view["plan"]["version"], "approve", key="approve")


def durable_wait(client, run_id):
    steps = journal(client, run_id)
    plans = [
        step["id"] for step in steps if step["name"] == "por.llm" and step["success"]
    ]
    return plans and any(
        step["name"] == "DBOS.sleep" and step["id"] > max(plans) for step in steps
    )


def reach_boundary(client, run_id, owner, child, directory, case):
    if case == "A":
        require(
            client.native(run_id).status == "ENQUEUED",
            "Root must still be in its native queue",
        )
        return {"boundary": case}
    if case in {"B1", "B2"}:
        phase = "awaiting_clarification" if case == "B1" else "awaiting_approval"
        child.wait(
            lambda: surface(client, run_id, owner)["status"] == phase
            and durable_wait(client, run_id),
            phase + " and a journaled receive deadline",
        )
        view = surface(client, run_id, owner)
        return {
            "boundary": case,
            "human_version": view["clarification" if case == "B1" else "plan"][
                "version"
            ],
        }
    view = child.wait(
        lambda: ready_for_approval(client, run_id, owner), "Brief approval"
    )
    approve(client, run_id, owner, view)
    path = directory / "boundary.json"
    child.wait(path.exists, f"{case} injected boundary")
    if case == "C":
        child.wait(
            lambda: "internal_knowledge" in specialist_steps(journal(client, run_id)),
            "sibling specialist Step commit",
        )
    return json.loads(path.read_text(encoding="utf-8"))


def verify_boundary(case, marker, before, run_id):
    from test_dbos_datasource import checkpoints

    steps = {step["id"]: step for step in before["root_steps"]}
    specialists = specialist_steps(before["root_steps"])
    marker_step = marker.get("step")
    require(
        not any(
            receipt["status"] == "admitted"
            for group in ("model_receipts", "tool_receipts")
            for receipt in before[group].values()
        ),
        "Physical receipts must have settled before this interruption",
    )
    if case == "A":
        require(
            before["native"] == "ENQUEUED"
            and not steps
            and not before["native_attempts"],
            "Queued boundary must have zero Journal prefix and zero native attempts",
        )
    elif case == "C":
        require(
            set(specialists) == {"internal_knowledge"}
            and marker_step not in steps
            and marker["artifact_id"] in before["memory_refs"],
            "C must have a saved Public Signal artifact but no committed Public Signal Step",
        )
    elif case in {"D", "E", "F1", "F2", "F3"}:
        require(set(specialists) == ROLES, "Both specialist results must be committed")
    if case == "D":
        require(
            len(model_steps(before["root_steps"])) == 1,
            "D must precede the next Manager model",
        )
    if case == "E":
        require(
            len(model_steps(before["root_steps"])) == 1
            and sum(
                row["stage"] == "manager_research"
                for row in before["model_receipts"].values()
            )
            == 2
            and marker_step not in steps,
            "E must contain a settled Manager receipt with an uncommitted native model Step",
        )
    if case in {"F1", "F2"}:
        committed = case == "F2"
        require(
            marker_step not in steps
            and not before["report_event"]
            and before["report_message"] == committed
            and (marker_step in checkpoints(run_id)) == committed,
            "Report transaction checkpoint must agree with the selected boundary",
        )
        marker["datasource_checkpoint_committed"] = committed
    if case == "F3":
        require(
            before["native"] == "SUCCESS"
            and before["lifecycle_native"] == "PENDING"
            and before["lifecycle_outcome"]["status"] == "completed"
            and before["report_event"],
            "F3 must follow the native lifecycle outcome and precede delivery of done",
        )


def ready_for_approval(client, run_id, owner):
    view = surface(client, run_id, owner)
    return view if view.get("can_approve") else None


def begin_after_restart(child, client, run_id, owner, case, before, marker):
    from manager_sdk_support import CLARIFICATION_ANSWERS

    target = lifecycle_id(run_id) if case == "F3" else run_id
    attempts = (
        before["lifecycle_attempts"] if case == "F3" else before["native_attempts"]
    )
    child.wait(
        lambda: client.native(target).recovery_attempts > attempts, "native new attempt"
    )
    view = None
    if case in {"B1", "B2"}:
        view = surface(client, run_id, owner)
        item = view["clarification" if case == "B1" else "plan"]
        require(
            item["version"] == marker["human_version"],
            "Human interaction version changed on replay",
        )
    if case == "B1":
        client.clarify(
            run_id,
            owner,
            marker["human_version"],
            CLARIFICATION_ANSWERS[0],
            key="clarification",
        )
    if case in {"A", "B1"}:
        view = child.wait(
            lambda: ready_for_approval(client, run_id, owner),
            "new Brief ready for approval",
        )
        return "brief_ready", view
    if case == "B2":
        approve(client, run_id, owner, view)
    if case in {"B2", "D", "E"}:
        child.wait(
            lambda: len(model_steps(journal(client, run_id)))
            > len(model_steps(before["root_steps"])),
            "first new committed Manager model Step",
        )
        return "new_manager_model_step", None
    if case == "C":
        child.wait(
            lambda: "public_signal" in specialist_steps(journal(client, run_id)),
            "Public Signal legitimately rerun and committed",
        )
        return "public_signal_step_committed", None
    if case in {"F1", "F2"}:
        child.wait(
            lambda: client.client.get_event(run_id, "report", 0), "native report Event"
        )
        return "native_report_event", None
    child.wait(
        lambda: surface(client, run_id, owner)["events_complete"],
        "one terminal delivery",
    )
    return "terminal_delivered", None


def signals(directory, phase):
    path = directory / f"{phase}-effects.jsonl"
    if not path.is_file():
        return {}
    records = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    return dict(Counter(f"{row['kind']}:{row['stage']}" for row in records))


def journal_prefix_preserved(before, after, key):
    later = {step["id"]: step for step in after[key]}
    return all(later.get(step["id"]) == step for step in before[key])


def receipt_totals_agree(after):
    models = list(after["model_receipts"].values())
    tools = list(after["tool_receipts"].values())
    usage = after["usage"]
    return (
        all(
            model["status"] == "returned" and model["usage"]["usage_complete"]
            for model in models
        )
        and all(tool["status"] == "returned" for tool in tools)
        and usage["usage_complete"]
        and usage["model_calls"] == len(models)
        and usage["tool_calls"] == sum(not tool["internal"] for tool in tools)
        and usage["search_calls"] == sum(tool["search"] for tool in tools)
        and all(
            usage[key] == sum(model["usage"][key] for model in models)
            for key in TOKEN_FIELDS
        )
    )


def expected_effects(case):
    effects = {
        "model:plan_research": 2 if case == "B1" else 1,
        "model:manager_research": 4,
        "model:public_signal_agent": 2,
        "model:internal_knowledge_agent": 2,
        "model:report_agent": 1,
        "tool:public_signal": 1,
        "tool:internal_knowledge": 1,
    }
    if case == "C":
        effects["model:public_signal_agent"] += 2
        effects["tool:public_signal"] += 1
    if case == "E":
        effects["model:manager_research"] += 1
    return effects


def closeout(client, run_id, owner, after, effects, case):
    view = surface(client, run_id, owner)
    frames = client.read_events(run_id, owner, 0, 10000)
    counts = Counter(event["type"] for event in frames)
    reports = [event["content"] for event in frames if event["type"] == "report"]
    done = [event for event in frames if event["type"] == "done"]
    settlements = [event for event in frames if event["type"] == "settlement"]
    final = (
        client.client.retrieve_workflow(run_id).get_result()
        if after["native"] == "SUCCESS"
        else {}
    )
    outcome = after["lifecycle_outcome"] or {}
    terminal_ok = (
        after["native"] == after["lifecycle_native"] == "SUCCESS"
        and view["status"] == outcome.get("status") == "completed"
        and view["settlement"] == outcome.get("settlement") == "settled"
        and view["events_complete"]
        and len(reports) == len(done) == len(settlements) == 1
        and reports[0] == view["report"] == final["report"]["final"]
        and done[0]["status"] == "completed"
        and settlements[0]["status"] == "settled"
        and counts["agent_report"] == 2
        and final["report_approval"]["approved"]
    )
    budgets_match = (
        outcome.get("usage") == view["usage"] == after["usage"]
        and receipt_totals_agree(after)
        and sum(count for key, count in effects.items() if key.startswith("model:"))
        == len(after["model_receipts"])
        and sum(count for key, count in effects.items() if key.startswith("tool:"))
        == after["usage"]["tool_calls"]
    )
    return {
        "terminal_consistent": terminal_ok,
        "budget_consistent": budgets_match,
        "event_counts": dict(counts),
        "delivery_count": len(reports),
        "duplicate_deliveries": max(0, len(reports) - 1),
        "event_report_digest": digest(reports[0]) if reports else None,
        "api_status": view["status"],
        "api_settlement": view["settlement"],
        "expected_effects": expected_effects(case),
        "effects_total": effects,
        "unexpected_extra_effects": dict(
            Counter(effects) - Counter(expected_effects(case))
        ),
    }


def run_sample(directory, case, values):
    from test_dbos_process import configuration, initial

    client = RunClient()
    owner = "recovery-benchmark"
    executor_id = "bench-recovery-" + uuid4().hex[:12]
    first = restart = None
    try:
        phase = "control" if case == "control" else "first"
        first = ExecutorProcess(directory, phase, case, executor_id)
        values["first_pid"] = first.ready()
        cfg = configuration(directory)
        run_id = client.create(
            owner, uuid4().hex, {"topic": "brand recall"}, cfg, initial()
        )[0]["run_id"]
        values["run_id"] = run_id
        active = first
        if case == "control":
            view = first.wait(
                lambda: ready_for_approval(client, run_id, owner), "control Brief"
            )
            approve(client, run_id, owner, view)
        else:
            marker = reach_boundary(client, run_id, owner, first, directory, case)
            before = state(client, run_id)
            values.update(boundary=marker, before=before)
            verify_boundary(case, marker, before, run_id)
            killed_at = now()
            values.update(
                kill_exit_code=first.hard_kill(),
                killed_utc=killed_at,
                kill_verified=True,
            )
            require(values["first_pid"] > 0, "Missing interrupted Executor PID")
            restart = active = ExecutorProcess(directory, "restart", case, executor_id)
            values["restart_utc"] = restart.started_utc
            values["restart_pid"] = restart.ready()
            values["restart_ready_s"] = round(monotonic() - restart.started, 3)
            milestone, view = begin_after_restart(
                restart, client, run_id, owner, case, before, marker
            )
            values.update(
                milestone=milestone,
                restart_to_progress_s=round(monotonic() - restart.started, 3),
            )
            if view is not None:
                approve(client, run_id, owner, view)

        active.wait(
            lambda: surface(client, run_id, owner)["events_complete"]
            and client.native(lifecycle_id(run_id)).status == "SUCCESS"
            and client.native(run_id + ":events").status == "SUCCESS",
            "Run, Lifecycle and event relay completion",
        )
        if restart:
            values["restart_to_terminal_s"] = round(monotonic() - restart.started, 3)
        after = state(client, run_id)
        values["after"] = after
        first_effects = signals(directory, phase)
        restart_effects = signals(directory, "restart")
        effects = dict(Counter(first_effects) + Counter(restart_effects))
        values.update(
            effects_first=first_effects,
            effects_after_restart=restart_effects,
            **closeout(client, run_id, owner, after, effects, case),
        )
        if restart:
            old_specialists = specialist_steps(before["root_steps"])
            values.update(
                journal_prefix_preserved=journal_prefix_preserved(
                    before, after, "root_steps"
                )
                and journal_prefix_preserved(before, after, "lifecycle_steps"),
                committed_specialist_steps_reused=len(old_specialists)
                if before["native"] != "SUCCESS"
                else 0,
                specialists_in_already_completed_root=len(old_specialists)
                if before["native"] == "SUCCESS"
                else 0,
                committed_specialists_reexecuted=sum(
                    bool(
                        restart_effects.get(f"model:{role}_agent")
                        or restart_effects.get(f"tool:{role}")
                    )
                    for role in old_specialists
                ),
                legitimate_specialist_reruns=int(
                    case == "C"
                    and (
                        restart_effects.get("model:public_signal_agent") == 2
                        and restart_effects.get("tool:public_signal") == 1
                    )
                ),
                legitimate_manager_model_reruns=int(
                    case == "E" and effects.get("model:manager_research") == 5
                ),
                new_model_calls=len(
                    after["model_receipts"].keys() - before["model_receipts"].keys()
                ),
                new_tool_receipts=len(
                    after["tool_receipts"].keys() - before["tool_receipts"].keys()
                ),
                new_business_tool_calls=after["usage"]["tool_calls"]
                - before["usage"]["tool_calls"],
                old_receipts_preserved=all(
                    after[key].get(id_) == receipt
                    for key in ("model_receipts", "tool_receipts")
                    for id_, receipt in before[key].items()
                ),
            )
        passed = (
            values["terminal_consistent"]
            and values["budget_consistent"]
            and values["expected_effects"] == effects
            and values.get("journal_prefix_preserved", True)
            and not values.get("committed_specialists_reexecuted")
            and values.get("old_receipts_preserved", True)
        )
        values["status"] = "pass" if passed else "fail"
    finally:
        for child in (restart, first):
            if child:
                child.close()


def main():
    parser = arguments(__doc__)
    parser.add_argument("--cases", nargs="+", choices=[*CASES, "control"])
    parser.add_argument("--first-repetition", type=int, default=1)
    parser.add_argument(
        "--logs", required=True, type=Path, help="Directory for private Executor logs"
    )
    args = parser.parse_args()
    assert args.repetitions > 0 and args.first_repetition > 0
    samples = [
        (case, repeat)
        for repeat in range(
            args.first_repetition, args.first_repetition + args.repetitions
        )
        for case in (args.cases or CASES)
    ]
    if args.cases is None and args.first_repetition == 1:
        samples.insert(0, ("control", 1))
    failures = 0
    output = None
    for case, repeat in samples:
        name = f"{case}-{repeat}"
        directory = (args.logs / name).resolve()
        directory.mkdir(parents=True, exist_ok=False)
        values = {"sample": name, "case": case, "repeat": repeat, "started_utc": now()}
        start = monotonic()
        with database(args.postgres_port):
            if output is None:
                metadata = environment()
                metadata["model"] = "controlled SDK model and fixed provider attempts"
                output = Records(args.output, "02-dbos-recovery", metadata)
            try:
                run_sample(directory, case, values)
            except Exception as exc:
                values.update(status="error", errors=error_type(exc))
                if isinstance(exc, BoundaryError):
                    values["boundary_failure"] = str(exc)
        values["duration_s"] = round(monotonic() - start, 3)
        output.add(values)
        failures += values["status"] != "pass"
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
