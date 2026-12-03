"""Isolated Executor for experiment 02. Only model/tool responses and barriers are injected."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

from dbos import DBOS
from sqlalchemy import event

from evaluation.research_benchmark.common import TESTS
from open_deep_research.runtime import agent_tool
from open_deep_research.runtime.sdk_runtime import MeteredModel
from open_deep_research.web import executor
from open_deep_research.workflow import dbos_workflow, manager, transactions
from open_deep_research.workflow.dbos_config import RECOVERY
from open_deep_research.workflow.execution import stage_context


def put_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def install(directory, phase, boundary, patch):
    sys.path.insert(0, str(TESTS))
    # The existing process fixture installs its localhost-only socket guard.
    import dbos_process_fixture  # noqa: F401
    from manager_sdk_support import install_sdk

    patch.setattr(executor, "_configured_tracing", lambda: False)
    lock = Lock()
    effect_file = directory / f"{phase}-effects.jsonl"

    def effect(kind, stage):
        with lock, effect_file.open("a", encoding="utf-8") as log:
            print(json.dumps({"kind": kind, "stage": stage}), file=log)

    install_sdk(
        patch,
        directory,
        "clarify" if boundary == "B1" else "normal",
        on_plan=lambda _: effect("model", "plan_research"),
    )
    model_factory = manager.sdk_model
    discover = manager.discover_role_tools

    @asynccontextmanager
    async def measure_model(*args, **kwargs):
        async with model_factory(*args, **kwargs) as model:
            original = model.get_response

            async def respond(**parameters):
                effect("model", stage_context.get().name)
                return await original(**parameters)

            model.get_response = respond
            yield model

    def measure_tool(role, declaration):
        original = declaration.sdk_tool.on_invoke_tool

        async def run(*args, **kwargs):
            effect("tool", role)
            return await original(*args, **kwargs)

        return replace(
            declaration, sdk_tool=replace(declaration.sdk_tool, on_invoke_tool=run)
        )

    async def discover_tools(config, role, spec):
        return [measure_tool(role, tool) for tool in await discover(config, role, spec)]

    patch.setattr(manager, "sdk_model", measure_model)
    patch.setattr(manager, "discover_role_tools", discover_tools)
    if phase == "first":
        install_boundary(directory, boundary, patch)


def install_boundary(directory, boundary, patch):
    def mark(**details):
        put_json(
            directory / "boundary.json",
            {
                "boundary": boundary,
                "workflow": DBOS.workflow_id,
                "step": DBOS.step_id,
                **details,
            },
        )

    async def park(**details):
        mark(**details)
        await asyncio.Event().wait()

    def park_delivery(_session=None):
        mark()
        if not Event().wait(120):
            raise TimeoutError("Controller did not terminate the isolated Executor")

    if boundary == "C":
        save = agent_tool.save_memory

        async def save_then_park(run_id, role, ref, value):
            await save(run_id, role, ref, value)
            if role == "public_signal":
                await park(artifact_id=ref)

        patch.setattr(agent_tool, "save_memory", save_then_park)
    elif boundary == "D":
        accept = manager._ManagerResearch._accept

        async def park_before_accept(self, harness, final=None):
            roles = {
                call.tool_name
                for call in harness.results.values()
                if call.status == "succeeded"
            }
            if {"public_signal", "internal_knowledge"} <= roles:
                await park()
            return await accept(self, harness, final)

        patch.setattr(manager._ManagerResearch, "_accept", park_before_accept)
    elif boundary == "E":
        get_response = MeteredModel.get_response

        async def settle_then_park(self, *args, **kwargs):
            result = await get_response(self, *args, **kwargs)
            if stage_context.get().name == "manager_research" and any(
                item.type == "function_call" and item.name == "report_agent"
                for item in result.output
            ):
                await park()
            return result

        patch.setattr(MeteredModel, "get_response", settle_then_park)
    elif boundary in {"F1", "F2"}:
        commit = transactions._commit_stage

        def report_commit(scope, status, report, error):
            if report is not None and boundary == "F1":
                park_delivery()
            result = commit(scope, status, report, error)
            if report is not None and boundary == "F2":
                event.listen(
                    transactions.business_datasource().sql_session(),
                    "after_commit",
                    park_delivery,
                    once=True,
                )
            return result

        patch.setattr(transactions, "_commit_stage", report_commit)
    elif boundary == "F3":
        send = dbos_workflow.send_event

        async def park_before_terminal(run_id, kind, **kwargs):
            if kind == "_terminal":
                await park()
            return await send(run_id, kind, **kwargs)

        patch.setattr(dbos_workflow, "send_event", park_before_terminal)


def main():
    import pytest

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("phase", choices=["first", "restart", "control"])
    parser.add_argument("boundary")
    parser.add_argument("executor_id")
    parser.add_argument("nonce")
    args = parser.parse_args()
    with pytest.MonkeyPatch.context() as patch:
        install(args.directory, args.phase, args.boundary, patch)
        queues = [RECOVERY] if args.boundary == "A" and args.phase == "first" else None
        executor.launch(args.executor_id, queues=queues)
        put_json(
            args.directory / f"{args.phase}-ready.json",
            {
                "pid": os.getpid(),
                "parent_pid": os.getppid(),
                "nonce": args.nonce,
            },
        )
        try:
            stop = args.directory / f"{args.phase}-stop"
            while not stop.exists():
                time.sleep(0.05)
        finally:
            DBOS.destroy(workflow_completion_timeout_sec=2)


if __name__ == "__main__":
    main()
