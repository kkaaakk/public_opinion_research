# ruff: noqa: E402
"""Real DBOS subprocess with controlled SDK inference and durable external effects."""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import time
from pathlib import Path

os.environ.update(
    PYTHON_DOTENV_DISABLED="1",
    OPENAI_AGENTS_DISABLE_TRACING="1",
    LANGSMITH_TRACING="false",
    LANGCHAIN_TRACING_V2="false",
)
import dotenv

dotenv.load_dotenv = lambda *a, **kw: False
_original_connect = socket.socket.connect


def local_connect(self, address):
    if isinstance(address, tuple) and address[0] not in {
        "127.0.0.1",
        "::1",
        "localhost",
    }:
        raise AssertionError("Fault fixture attempted external network")
    return _original_connect(self, address)


socket.socket.connect = local_connect

import pytest
from dbos import DBOS
from manager_sdk_support import install_sdk

from open_deep_research.configuration import Configuration
from open_deep_research.web.executor import launch
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    admit_tool_call,
    start_operation,
)


def install(directory, scenario):
    patch = pytest.MonkeyPatch()
    plan_mode = {
        "clarification": "clarify",
        "clarification-deadline": "clarify",
        "multi-clarification": "clarify-3",
        "planning-release": "clarify-2",
    }.get(scenario, "normal")

    def record_plan(prompt):
        with sqlite3.connect(directory / "planning.db") as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS plan_requests(id INTEGER PRIMARY KEY, prompt TEXT)"
            )
            db.execute("INSERT INTO plan_requests(prompt) VALUES (?)", (prompt,))

    async def record_revision(_):
        path = directory / "revision-calls"
        first_call = not path.exists()
        with path.open("a", encoding="utf-8") as log:
            log.write("call\n")
        if scenario == "revision-retry" and first_call:
            raise RuntimeError("Settled provider failure before the user's retry")

    install_sdk(
        patch,
        directory / "t",
        plan_mode,
        on_plan=record_plan if plan_mode != "normal" else None,
        on_revision=record_revision if scenario.startswith("revision-") else None,
    )
    return patch


@DBOS.step(preemptible=False)
async def ownership_step(request):
    directory = Path(request["directory"])
    run_id = request["run_id"]
    wf, executor = DBOS.workflow_id, DBOS.executor_id
    await asyncio.to_thread(
        admit_tool_call,
        Configuration(),
        run_id,
        wf,
        executor,
        "probe-call",
        "external_write",
        False,
    )
    await asyncio.to_thread(
        start_operation,
        run_id,
        wf,
        executor,
        "probe",
        "probe-call",
        "external_write",
        "test",
    )
    (directory / "old-active").write_text(executor)
    while not (directory / "ownership.release").exists():
        await asyncio.sleep(0.05)
    try:
        await asyncio.to_thread(
            admit_tool_call,
            Configuration(),
            run_id,
            wf,
            executor,
            "stale-call",
            "external_write",
            False,
        )
        await asyncio.to_thread(
            start_operation,
            run_id,
            wf,
            executor,
            "stale",
            "stale-call",
            "external_write",
            "test",
        )
    except ExecutionControlError:
        (directory / "old-denied").write_text("stale executor denied")
        raise
    raise AssertionError("A stale executor was admitted")


@DBOS.workflow(name="por.test.ownership")
async def ownership_workflow(request):
    return await ownership_step(request)


def main():
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("--scenario", default="normal")
    p.add_argument("--executor", required=True)
    args = p.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    patch = install(args.directory, args.scenario)
    launch(
        args.executor,
        queues=os.environ.get("TEST_EXECUTOR_QUEUES", "").split(",")
        if os.environ.get("TEST_EXECUTOR_QUEUES")
        else None,
    )
    (args.directory / "executor-ready").write_text("ready")
    try:
        while not (args.directory / "stop").exists():
            time.sleep(0.1)
    finally:
        DBOS.destroy()
        from open_deep_research.observability.telemetry import shutdown_telemetry

        shutdown_telemetry()
        patch.undo()


if __name__ == "__main__":
    main()
