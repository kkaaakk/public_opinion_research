"""Kill/restart genuine Executors against isolated PostgreSQL."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from dbos_support import (  # noqa:F401
    holds_business_slot,
    stage_observations,
)
from test_python_workflow import config, initial

from open_deep_research.web.durable import RunClient
from open_deep_research.web.run_data import RunConflict
from open_deep_research.workflow.dbos_config import native_client
from open_deep_research.workflow.dbos_workflow import commit_status

pytestmark = pytest.mark.integration


def stage_status(step):
    """Read the transition a stage transaction recorded, if it committed one."""
    return commit_status(step)


def start(directory, executor, scenario="normal", *, queues=None):
    output = (directory / (executor + ".log")).open("w", encoding="utf-8")
    env = {
        **os.environ,
        "PYTHON_DOTENV_DISABLED": "1",
        "OPENAI_AGENTS_DISABLE_TRACING": "1",
    }
    if queues is not None:
        env["TEST_EXECUTOR_QUEUES"] = queues
    for key in list(env):
        if key.endswith(("_API_KEY", "_TOKEN", "_SECRET")):
            env.pop(key)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("dbos_process_fixture.py")),
            str(directory),
            "--executor",
            executor,
            "--scenario",
            scenario,
        ],
        env=env,
        stdout=output,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    output.close()
    return proc


def kill_owned(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        # The venv redirector owns a child interpreter; kill only this created tree.
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    else:
        process.kill()
    process.wait(timeout=10)


def wait(predicate, process, directory, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        if process.poll() is not None:
            raise AssertionError(
                "\n".join(
                    p.read_text(encoding="utf-8")[-7000:]
                    for p in directory.glob("*.log")
                )
            )
        time.sleep(0.1)
    raise AssertionError(
        "Process did not reach native boundary: "
        + "\n".join(
            p.read_text(encoding="utf-8")[-4000:] for p in directory.glob("*.log")
        )
    )


def effect_count(directory, table="invocations"):
    if not (directory / "external.db").exists():
        return 0
    with sqlite3.connect(directory / "external.db") as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return db.execute("SELECT count(*) FROM " + table).fetchone()[0] if exists else 0


def plan_prompts(directory):
    with sqlite3.connect(directory / "planning.db") as db:
        return [
            row[0] for row in db.execute("SELECT prompt FROM plan_requests ORDER BY id")
        ]


def configuration(directory):
    return config(
        memory={"recent_model_turns": 1},
        allow_clarification=True,
        research_model="openai:fixture-review",
        max_structured_output_retries=1,
        budget_enabled=True,
        max_model_calls=100,
    )


def test_approval_process_restart_uses_committed_plan(pg_database, tmp_path):
    client = RunClient()
    directory = tmp_path
    executor = "approval-" + uuid4().hex
    cfg = configuration(directory)
    process = start(directory, executor)
    restart = None
    try:
        wait(lambda: (directory / "executor-ready").exists(), process, directory)
        run = client.create(
            "alice", "approval", {"topic": "brand recall"}, cfg, initial()
        )[0]
        wait(
            lambda: client.get(run["run_id"], "alice")["status"] == "awaiting_approval",
            process,
            directory,
        )
        plan = client.get(run["run_id"], "alice")["plan"]
        units_before = [u["id"] for u in stage_observations(run["run_id"])]
        kill_owned(process)
        client.approve(run["run_id"], "alice", plan["version"], "approve", key="approve")
        (directory / "executor-ready").unlink()
        restart = start(directory, executor)
        wait(
            lambda: client.get(run["run_id"], "alice")["status"] == "completed",
            restart,
            directory,
        )
        result = client.get(run["run_id"], "alice")
        assert result["plan"] == dict(plan, locked=True)
        assert result["usage"]["model_calls"] > 0
        assert set(units_before) <= {u["id"] for u in stage_observations(run["run_id"])}
        assert result["usage"]["tool_calls"] == 2
    finally:
        for child in (process, restart):
            if child and child.poll() is None:
                kill_owned(child)


@pytest.mark.parametrize("report_first", [True, False], ids=["report-first", "cancel-first"])
def test_report_and_cancel_commit_order_survives_executor_crash(
    pg_database, tmp_path, monkeypatch, report_first,
):
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from test_dbos_datasource import business_events, checkpoints

    from open_deep_research.web import runs, server
    from open_deep_research.web.run_data import lifecycle_id
    from open_deep_research.workflow.dbos_config import domain_engine

    client = RunClient()
    token = "test-report-crash-http-only"
    owner = "operator"
    monkeypatch.setattr(server, "WEB_API_TOKEN", token)
    monkeypatch.setattr(runs, "get_run_client", lambda: client)
    executor = "report-crash-" + uuid4().hex
    scenario = "report-crash-after-commit" if report_first else "report-crash-before-commit"
    process = start(tmp_path, executor, scenario)
    restart = None
    crash = tmp_path / "crash-executor"
    try:
        ready = tmp_path / "executor-ready"
        wait(ready.exists, process, tmp_path)
        run_id = client.create(
            owner, "report-crash", {"topic": "brand recall"}, configuration(tmp_path), initial()
        )[0]["run_id"]
        wait(lambda: client.get(run_id, owner)["can_approve"], process, tmp_path)
        plan = client.get(run_id, owner)["plan"]
        client.approve(run_id, owner, plan["version"], "approve", key="approve")

        boundary = tmp_path / "report-boundary"
        wait(boundary.exists, process, tmp_path)
        step = int(boundary.read_text(encoding="utf-8"))
        assert (step in checkpoints(run_id)) is report_first
        assert all(
            item["function_id"] != step
            for item in client.client.list_workflow_steps(run_id)
        )
        committed = [item for item in business_events(run_id) if item["type"] == "report"]
        assert len(committed) == int(report_first)
        assert client.client.get_event(run_id, "report", 0) is None
        assert client.native(run_id).status == "PENDING"
        attempts = client.native(run_id).recovery_attempts

        def receipts():
            with domain_engine().connect() as db:
                return {
                    table: db.execute(
                        text(f"SELECT * FROM por_domain.{table} WHERE run_id=:r ORDER BY id"),
                        {"r": run_id},
                    ).all()
                    for table in ("model_attempts", "tool_calls")
                }

        before = receipts()
        assert all(before.values())
        assert all(row.status == "returned" for rows in before.values() for row in rows)
        stopped = client.cancel(run_id, owner)
        assert stopped["cancel_requested"] and stopped["native_status"] == "PENDING"
        crash.touch()
        assert process.wait(timeout=15) == 73
        assert client.native(run_id).status == "PENDING"

        ready.unlink()
        restart = start(tmp_path, executor)
        wait(lambda: client.get(run_id, owner)["events_complete"], restart, tmp_path)
        native = client.native(run_id)
        assert native.recovery_attempts > attempts and native.status == "SUCCESS"

        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(server.app) as http:
            path = "/api/runs/" + run_id
            response = http.get(path, headers=headers)
            assert response.status_code == 200, response.text
            snapshot = response.json()
            stream = http.get(path + "/events", headers=headers)
            assert stream.status_code == 200, stream.text
        frames = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        outcome = client.client.get_event(lifecycle_id(run_id), "outcome", 0)
        expected = "completed" if report_first else "cancelled"
        assert snapshot["status"] == outcome["status"] == expected
        assert [item["status"] for item in frames if item["type"] == "done"] == [expected]
        assert [item["status"] for item in frames if item["type"] == "settlement"] == ["settled"]
        assert snapshot["usage"] == outcome["usage"] == stopped["usage"]
        assert receipts() == before
        assert [item["content"] for item in frames if item["type"] == "report"] == [
            item["content"] for item in committed
        ]
        assert snapshot["report"] == (committed[0]["content"] if report_first else "")
    finally:
        crash.touch()
        (tmp_path / "stop").touch()
        for child in (process, restart):
            if child is not None and child.poll() is None:
                try:
                    child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    kill_owned(child)


def test_live_old_executor_is_fenced_after_public_recovery(pg_database, tmp_path):
    from open_deep_research.workflow.dbos_config import CONTROL, RECOVERY, VERSION

    client = RunClient()
    directory = tmp_path
    old_id = "old-" + uuid4().hex
    new_id = "new-" + uuid4().hex
    old = start(directory, old_id, queues="por-control,por-business,por-lifecycle")
    new = None
    try:
        wait(lambda: (directory / "executor-ready").exists(), old, directory)
        cfg = configuration(directory)
        run = client.create(
            "alice", "old-alive", {"topic": "brand recall"}, cfg, initial()
        )[0]
        wait(
            lambda: client.get(run["run_id"], "alice")["status"] == "awaiting_approval",
            old,
            directory,
        )
        probe = run["run_id"] + ":ownership-probe"
        client.client.enqueue(
            {
                "workflow_name": "por.test.ownership",
                "queue_name": CONTROL,
                "workflow_id": probe,
                "app_version": VERSION,
            },
            {"run_id": run["run_id"], "directory": str(directory)},
        )
        wait(lambda: (directory / "old-active").exists(), old, directory)
        assert (directory / "old-active").read_text() == old_id
        assert old.poll() is None
        client.client.cancel_workflow(probe, cancel_children=True)
        client.client.resume_workflow(probe, queue_name=RECOVERY)
        new = start(directory, new_id, queues=RECOVERY)
        wait(lambda: client.native(probe).status == "ERROR", new, directory)
        assert client.native(probe).executor_id == new_id
        assert old.poll() is None
        (directory / "ownership.release").write_text("continue")
        wait(lambda: (directory / "old-denied").exists(), old, directory)
        from open_deep_research.budget import BudgetManager
        from open_deep_research.workflow.dbos_config import domain_engine

        with domain_engine().connect() as db:
            usage = BudgetManager.get_usage(db, run["run_id"])
            assert (usage["tool_calls"], usage["search_calls"]) == (1, 0)
        assert effect_count(directory) == 0
    finally:
        for process in (old, new):
            if process:
                kill_owned(process)


@pytest.mark.parametrize(
    "pg_database", [{"RUN_MAX_ACTIVE": 2, "RUN_OWNER_ACTIVE": 1}], indirect=True
)
def test_two_executors_enforce_native_global_owner_limits_and_session_mutex(
    pg_database, tmp_path
):
    from open_deep_research.workflow.dbos_config import BUSINESS

    client = RunClient()
    directory = tmp_path
    first = start(directory, "queue-a-" + uuid4().hex)
    second = None
    try:
        wait(lambda: (directory / "executor-ready").exists(), first, directory)
        cfg = configuration(directory)
        a = client.create("alice", "a", {"topic": "a"}, cfg, initial())[0]
        wait(lambda: client.get(a["run_id"], "alice")["can_approve"], first, directory)
        with pytest.raises(RunConflict, match="active research"):
            client.create(
                "alice",
                "same",
                {"topic": "same"},
                cfg,
                initial(),
                session_id=a["research_session_id"],
            )
        independent = client.create(
            "alice", "independent", {"topic": "independent"}, cfg, initial()
        )[0]
        b = client.create("bob", "b", {"topic": "b"}, cfg, initial())[0]
        c = client.create("charlie", "c", {"topic": "c"}, cfg, initial())[0]
        wait(
            lambda: sum(
                client.native(run["run_id"]).status == "PENDING" for run in (a, independent, b, c)
            ) == 2,
            first,
            directory,
        )
        second = start(directory, "queue-b-" + uuid4().hex)
        active = native_client().list_workflows(
            name="por.run", queue_name=BUSINESS, status="PENDING",
            load_input=False, load_output=False,
        )
        assert len(active) == 2
        assert len({w.queue_partition_key for w in active}) == 2
        owner_run = next(w for w in active if w.queue_partition_key == "alice")
        next_alice = next(run for run in (a, independent) if run["run_id"] != owner_run.workflow_id)
        assert client.native(next_alice["run_id"]).status == "ENQUEUED"
        wait(lambda: client.get(owner_run.workflow_id, "alice")["can_approve"], first, directory)
        # Stop the extra test owners. DBOS's global ceiling does not give
        # the next owner of a free slot a deterministic priority.
        for competitor in (b, c):
            client.cancel(competitor["run_id"], competitor["owner"])
        client.cancel(owner_run.workflow_id, "alice")
        wait(
            lambda: client.get(next_alice["run_id"], "alice")["can_approve"],
            second,
            directory,
        )
    finally:
        for process in (first, second):
            if process:
                kill_owned(process)


@pytest.mark.parametrize("crash_round", [1, 2, 3])
def test_clarification_wait_survives_executor_kill_and_same_run_answer(
    pg_database, tmp_path, monkeypatch, crash_round
):
    """Replay a real recv and model journal with the original Executor identity."""
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient
    from manager_sdk_support import CLARIFICATION_ANSWERS

    from open_deep_research.web import server

    owner = "operator"
    token = "test-clarification-http-only"
    monkeypatch.setattr(server, "WEB_API_TOKEN", token)
    scenario = "clarification" if crash_round == 1 else "multi-clarification"
    total_rounds = 1 if crash_round == 1 else 3
    client = RunClient()
    executor = "brief-wait-" + uuid4().hex
    process = start(tmp_path, executor, scenario)
    restart = None
    try:
        wait(lambda: (tmp_path / "executor-ready").exists(), process, tmp_path)
        run_id = client.create(
            owner,
            "clarification-kill",
            {"topic": "ambiguous brand"},
            configuration(tmp_path),
            initial(),
        )[0]["run_id"]
        versions = []

        def pending_at(number, executor_process):
            wait(
                lambda: (client.get(run_id, owner)["clarification"] or {}).get("round")
                == number,
                executor_process,
                tmp_path,
            )
            pending = client.get(run_id, owner)
            assert pending["status"] == "awaiting_clarification"
            assert holds_business_slot(run_id)
            return pending["clarification"]

        def steps(workflow_id, name):
            return [
                step
                for step in client.client.list_workflow_steps(workflow_id)
                if step["function_name"] == name
            ]

        for number in range(1, crash_round + 1):
            versions.append(pending_at(number, process)["version"])
            if number < crash_round:
                client.clarify(
                    run_id, owner, versions[-1], CLARIFICATION_ANSWERS[number - 1],
                    key=f"clarify-{number}",
                )
        committed = steps(run_id, "por.llm")
        assert len(committed) == crash_round and all(step["output"] for step in committed)
        # The current receive has durably recorded its deadline after the
        # latest Plan step. Other internal DBOS waits can record sleeps too.
        wait(
            lambda: any(
                step["function_id"] > committed[-1]["function_id"]
                for step in steps(run_id, "DBOS.sleep")
            ),
            process,
            tmp_path,
        )
        units = [u["id"] for u in stage_observations(run_id)]

        kill_owned(process)
        assert effect_count(tmp_path) == 0
        assert len(plan_prompts(tmp_path)) == crash_round
        assert client.get(run_id, owner)["clarification"]["version"] == versions[-1]
        if crash_round == 2:
            # Both identical HTTP requests arrive before the Executor can recv.
            # DBOS accepts only one message for the reused request Key.
            with TestClient(
                server.app,
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "clarify-2"},
            ) as http:
                path = f"/api/runs/{run_id}"
                body = {"version": versions[-1], "answers": CLARIFICATION_ANSWERS[1]}
                with ThreadPoolExecutor(2) as pool:
                    responses = list(
                        pool.map(
                            lambda _: http.post(path + "/clarification", json=body),
                            range(2),
                        )
                    )
                assert [response.status_code for response in responses] == [200, 200]
                for response in responses:
                    assert response.json()["run_id"] == run_id
                    assert response.json()["clarification"]["version"] == versions[-1]
                assert http.get(path).json()["clarification"]["version"] == versions[-1]
        (tmp_path / "executor-ready").unlink()
        restart = start(tmp_path, executor, scenario)
        wait(lambda: (tmp_path / "executor-ready").exists(), restart, tmp_path)
        if crash_round != 2:
            restored = pending_at(crash_round, restart)
            assert restored["version"] == versions[-1]
            assert [u["id"] for u in stage_observations(run_id)] == units
            assert len(plan_prompts(tmp_path)) == crash_round
            client.clarify(
                run_id, owner, versions[-1], CLARIFICATION_ANSWERS[crash_round - 1],
                key=f"clarify-{crash_round}",
            )
        for number in range(crash_round + 1, total_rounds + 1):
            versions.append(pending_at(number, restart)["version"])
            client.clarify(
                run_id, owner, versions[-1], CLARIFICATION_ANSWERS[number - 1],
                key=f"clarify-{number}",
            )

        wait(
            lambda: client.get(run_id, owner)["can_approve"],
            restart,
            tmp_path,
        )
        assert effect_count(tmp_path) == 0
        plan = client.get(run_id, owner)["plan"]
        client.approve(run_id, owner, plan["version"], "approve", key="approve")
        wait(
            lambda: client.get(run_id, owner)["events_complete"],
            restart,
            tmp_path,
        )
        result = client.get(run_id, owner)
        assert result["status"] == "completed" and result["events_complete"]
        assert result["plan"]["locked"] and result["usage"]["tool_calls"] == 2
        assert result["completed_steps"].count("plan_research") == total_rounds + 1
        received = steps(run_id, "DBOS.recv")
        assert [step["output"]["version"] for step in received] == [*versions, plan["version"]]
        plan_steps = steps(run_id, "por.llm")
        assert len(plan_steps) == total_rounds + 1
        assert plan_steps[:crash_round] == committed
        prompts = plan_prompts(tmp_path)
        assert len(prompts) == total_rounds + 1
        for number, prompt in enumerate(prompts):
            assert prompt.count("\nUser response: ") == number
            for answers in CLARIFICATION_ANSWERS[:number]:
                assert next(iter(answers.values())) in prompt
    finally:
        kill_owned(process)
        if restart:
            kill_owned(restart)
