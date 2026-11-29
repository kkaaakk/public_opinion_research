"""Manager acceptance with controlled providers and a real SQLite DBOS journal."""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager

import pytest
from agents import Agent, Model
from agents.exceptions import UserError
from agents.items import ModelResponse
from agents.testing import assistant_message, function_call
from agents.tool_context import ToolContext
from agents.usage import Usage
from dbos import DBOS, DBOSClient, SetWorkflowID
from langchain_core.messages import HumanMessage
from sdk_model_support import install_inference
from sqlalchemy.engine import URL

from open_deep_research import budget
from open_deep_research.configuration import Configuration
from open_deep_research.runtime import sdk_runtime, tool_executor
from open_deep_research.runtime.agent_tool import specialist_tool
from open_deep_research.runtime.sdk_context import ObservedToolResult, SDKContextHarness
from open_deep_research.tools import business_tool
from open_deep_research.tools import manager as tools_manager
from open_deep_research.web import durable
from open_deep_research.web.run_data import RunJSON
from open_deep_research.workflow import dbos_workflow, manager
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    StageContext,
    stage_context,
    unconfirmed,
)

VERSION = "manager-round1-test"
BRIEF = "# Approved Brief\n\n## Scope\nEvaluate verifiable public and company evidence."
REPORT = "# Incident research\n\n## Evidence\nPublic and internal sources agree.\n\n## Response\nVerify the timeline before release."


@DBOS.workflow(name="por.test.manager")
async def _manager_workflow(run_id):
    return await manager.run_manager(run_id)


@pytest.fixture
def journal(tmp_path, monkeypatch):
    url = URL.create(
        "sqlite", database=str(tmp_path / "manager.sqlite")
    ).render_as_string()
    DBOS(
        config={
            "name": "por-manager-test",
            "application_version": VERSION,
            "system_database_url": url,
            "use_listen_notify": False,
            "console_log_level": "CRITICAL",
            "enable_otlp": False,
            "serializer": RunJSON(),
        }
    )
    DBOS.launch()
    DBOS.register_queue(
        dbos_workflow.BUSINESS, partition_concurrency=2, polling_interval_sec=0.05
    )
    client = DBOSClient(system_database_url=url, serializer=RunJSON())
    monkeypatch.setattr(sdk_runtime, "native_client", lambda: client)
    monkeypatch.setattr(dbos_workflow, "native_client", lambda: client)
    try:
        yield client
    finally:
        client.destroy()
        DBOS.destroy()


def _request():
    return {
        "owner": "alice",
        "data": {
            "config": {
                "configurable": {
                    "allow_clarification": True,
                    "allow_plan_feedback": False,
                    "budget_enabled": True,
                    "max_model_calls": 30,
                    "max_tool_calls": 4,
                    "max_search_calls": 4,
                    "research_model": "openai:controlled",
                    "final_report_model": "openai:report",
                }
            },
            "initial": {"messages": [HumanMessage(content="Investigate the incident")]},
            "request": {},
            "run_seconds": 60,
            "approval_seconds": 40,
        },
    }


@pytest.fixture
def domain_facts(monkeypatch):
    """Double only the PostgreSQL facts and relay; SDK and DBOS run as installed."""
    request = _request()
    models, tools, publications = {}, {}, []
    lock = threading.Lock()

    def begin(scope, workflow, executor, call, bounds):
        with lock:
            budget.require_physical_model_budget(
                scope.config,
                scope.initial_usage,
                {"model_calls": len(models)},
                reserve_report=scope.reserve_report,
            )
            assert call not in models
            models[call] = None
            return call

    def admit(config, run, workflow, executor, call, name, search):
        with lock:
            usage = {"tool_calls": len(tools), "search_calls": sum(tools.values())}
            if not budget.can_spend_tool_call(
                config, usage, {"tool_calls": 1, "search_calls": int(search)}
            ):
                return "rejected"
            assert call not in tools
            tools[call] = search
            return "admitted"

    async def ignore(*args, **kwargs):
        pass

    def current_usage(_run_id, initial, notes):
        assert all(models.values())
        actual = {}
        for receipt in models.values():
            actual = budget.merge_budget_usage(actual, receipt)
        return budget.compose_run_usage(
            initial,
            actual,
            {"tool_calls": len(tools), "search_calls": sum(tools.values())},
            notes,
        )

    monkeypatch.setattr(dbos_workflow, "read_request", lambda run: request)
    monkeypatch.setattr(durable, "validate_request", lambda req: None)
    monkeypatch.setattr(dbos_workflow, "_interaction_now", time.time)
    monkeypatch.setattr(dbos_workflow, "run_generation", lambda run: 0)
    monkeypatch.setattr(dbos_workflow, "send_event", ignore)
    monkeypatch.setattr(
        dbos_workflow,
        "commit_stage",
        lambda scope, status, **data: publications.append((scope.name, status)),
    )
    monkeypatch.setattr(StageContext, "observe", ignore)
    monkeypatch.setattr(budget, "start_model_attempt", begin)
    monkeypatch.setattr(
        budget,
        "finish_model_attempt",
        lambda run, call, receipt: models.update({call: receipt}),
    )
    monkeypatch.setattr(tool_executor, "admit_tool_call", admit)
    monkeypatch.setattr(tool_executor, "finish_tool_call", lambda *args: True)
    monkeypatch.setattr(tool_executor, "pending_agent_operations", lambda *args: {})
    monkeypatch.setattr(manager, "_physical_usage", current_usage)
    return request, models, tools, publications


def _call(name, call_id, arguments=None):
    return function_call(name, arguments or {}, call_id=call_id)


class _ControlledModel(Model):
    def __init__(self, infer):
        self.infer = infer

    async def get_response(self, **kwargs):
        output = await self.infer(kwargs)
        if isinstance(output, str):
            output = [assistant_message(output)]
        return ModelResponse(
            output=output,
            usage=Usage(requests=1, input_tokens=10, output_tokens=4, total_tokens=14),
            response_id=None,
        )

    def stream_response(self, **kwargs):
        raise AssertionError("Manager uses the non-streamed SDK")


def _install_model(monkeypatch, infer):
    @asynccontextmanager
    async def provider(ref, **kwargs):
        async def get_response(request):
            return await infer(ref, request)

        yield _ControlledModel(get_response)

    monkeypatch.setattr(manager, "sdk_model", provider)

    async def bounded(request):
        return await infer(
            request.model_ref,
            {
                "system_instructions": request.instructions,
                "input": request.input,
                "tools": request.tools,
            },
        )

    install_inference(monkeypatch, bounded)


async def _event(client, run, name):
    value = await client.get_event_async(run, name, timeout_seconds=10)
    if value is None:
        handle = await client.retrieve_workflow_async(run)
        if (await handle.get_status()).status == "ERROR":
            await handle.get_result()
    assert value is not None, name
    return value


async def _start(run):
    with SetWorkflowID(run):
        return await DBOS.start_workflow_async(_manager_workflow, run)


def test_approved_manager_rebuilds_committed_tool_results(
    journal, domain_facts, monkeypatch
):
    _, models, tools, publications = domain_facts
    contexts = {}

    async def scenario():
        parallel_started = asyncio.Event()
        schedules = iter(
            [
                [
                    _call("risk_assessment", "early-risk", {"input": "bypass review"}),
                    _call("public_signal", "public-left", {"input": "left"}),
                    _call("public_signal", "public-right", {"input": "right"}),
                    _call("internal_knowledge", "internal", {"input": "company"}),
                ],
                [_call("review_evidence", "initial-review")],
                [_call("public_signal", "public-gap", {"input": "timeline"})],
                [_call("review_evidence", "gap-review")],
                [
                    _call("risk_assessment", "risk", {"input": "assess"}),
                    _call(
                        "response_strategy", "early-strategy", {"input": "bypass risk"}
                    ),
                ],
                [_call("response_strategy", "strategy", {"input": "prepare"})],
                "Research complete.",
            ]
        )
        reviews = 0
        plans = 0

        @business_tool(domain="web_search", effect="read")
        async def web_search(context: ToolContext, query: str) -> str:
            contexts[query] = context.context
            if query in {"left", "right"}:
                if query == "left":
                    context.context.harness.rolling_summary = "left-only marker"
                if {"left", "right"} <= contexts.keys():
                    parallel_started.set()
                await asyncio.wait_for(parallel_started.wait(), timeout=4)
            return f"Public evidence for {query} [https://example.test/news]"

        @business_tool(domain="rag", effect="idempotent")
        async def rag_search(context: ToolContext, query: str) -> str:
            contexts[query] = context.context
            return "Internal timeline [SOURCE: handbook.md]"

        async def get_tools(config):
            return [web_search, rag_search]

        monkeypatch.setattr(tools_manager, "get_all_tools", get_tools)

        async def infer(ref, call):
            nonlocal reviews, plans
            prompt = call.get("system_instructions") or ""
            data = call["input"]
            rendered = f"{prompt} {data}"
            if ref == "openai:report":
                assert "Edited Brief" in rendered and "timeline report" in rendered
                return REPORT
            if "You prepare enterprise public-opinion research" in rendered:
                plans += 1
                if plans == 1:
                    return json.dumps(
                        {
                            "action": "ask_user",
                            "questions": [
                                {
                                    "id": "market",
                                    "text": "Which market?",
                                    "kind": "text",
                                    "options": [],
                                }
                            ],
                            "brief_md": "",
                        }
                    )
                assert "Shanghai" in rendered
                return json.dumps(
                    {"action": "ready", "questions": [], "brief_md": BRIEF}
                )
            if (
                "Revise the current enterprise public-opinion Research Brief"
                in rendered
            ):
                assert "check the timeline" in rendered
                return json.dumps(
                    {"brief_md": BRIEF + "\nInclude the requested timeline."}
                )
            if prompt.startswith(manager.MANAGER_PROMPT):
                return next(schedules)
            if "Compare the collected role reports" in rendered:
                reviews += 1
                assert all(
                    f"{task} report" in rendered
                    for task in ("left", "right", "company")
                )
                return json.dumps(
                    {
                        "research_complete": reviews == 2,
                        "next_tasks": []
                        if reviews == 2
                        else [
                            {
                                "task_id": "timeline",
                                "target_role": "public_signal",
                                "objective": "Verify the timeline",
                                "evidence_needed": "Public timestamps",
                                "reason": "Resolve inconsistent timing",
                            }
                        ],
                    }
                )
            if prompt.startswith("Assess enterprise public-opinion risk"):
                assert reviews == 2 and "timeline report" in rendered
                return "Assessment based on the reviewed evidence."
            if prompt.startswith("Develop an enterprise public-opinion response plan"):
                assert "Assessment based on" in rendered
                return "Response linked to verified claims."
            task = next(item["content"] for item in data if item.get("role") == "user")
            if task == "timeline":
                assert "Verify the timeline" in prompt
            outputs = [
                item["output"]
                for item in data
                if item.get("type") == "function_call_output"
            ]
            if task == "timeline" and outputs:
                if len(outputs) == 1:
                    return [
                        _call("web_search", "over-budget", {"query": "extra search"})
                    ]
                assert "tool or search budget exhausted" in outputs[-1]
            if outputs:
                return f"{task} report with cited evidence"
            name = "rag_search" if task == "company" else "web_search"
            assert [tool.name for tool in call["tools"]] == [name]
            return [_call(name, "shared-inner-id", {"query": task})]

        _install_model(monkeypatch, infer)
        run = "manager-full"
        handle = await _start(run)
        challenge = await _event(journal, run, "clarification")
        assert not contexts and len(models) == 1
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": challenge["version"],
                "skip": False,
                "answers": {"market": "Shanghai"},
            },
            topic="clarification",
        )
        plan = await _event(journal, run, "plan")
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": plan["version"],
                "decision": "revise",
                "feedback": "check the timeline",
                "revision_key_hash": "test-revision",
            },
            topic="approval",
        )
        revised = await _wait_plan(journal, run, 2)
        assert "requested timeline" in revised["brief"] and not contexts
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": revised["version"],
                "decision": "edit",
                "brief_md": BRIEF.replace("Approved Brief", "Edited Brief"),
            },
            topic="approval",
        )
        edited = await _wait_plan(journal, run, 3)
        for owner, version in (
            ("alice", revised["version"]),
            ("mallory", edited["version"]),
        ):
            await journal.send_async(
                run,
                {
                    "owner": owner,
                    "version": version,
                    "decision": "approve",
                },
                topic="approval",
            )
        assert (
            await journal.get_event_async(run, "brief_locked", timeout_seconds=0.1)
            is None
        )
        assert not contexts and not tools
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": edited["version"],
                "decision": "approve",
            },
            topic="approval",
        )

        result = await asyncio.wait_for(handle.get_result(), timeout=30)
        assert result["report"]["final"].startswith(REPORT)
        assert result["workflow"]["brief_version"] == edited["version"]
        assert result["workflow"]["round"] == 2
        assert [task.task_id for task in result["workflow"]["completed_tasks"]] == [
            "timeline"
        ]
        assert set(contexts) == {"left", "right", "company", "timeline"}
        left, right = contexts["left"], contexts["right"]
        assert left is not right and left.tool_executor is not right.tool_executor
        assert left.tool_executor.budget is right.tool_executor.budget
        assert (
            left.harness.rolling_summary == "left-only marker"
            and not right.harness.rolling_summary
        )
        assert (
            left.harness.last_settlement.succeeded
            and right.harness.last_settlement.succeeded
        )
        assert result["runtime"]["budget"]["model_calls"] == len(models)
        assert result["runtime"]["budget"]["tool_calls"] == len(tools) == 4

        steps = await journal.list_workflow_steps_async(run)
        names = [step["function_name"] for step in steps]
        assert names.count("por.manager_tool") == 10
        assert names.count("_model_call_step") == 7
        assert "por.agent_tool" not in names
        assert ("generate_final_report", "completed") in publications
        before = (len(models), len(tools))
        rewound = await journal.rewind_workflow_async(
            run,
            start_step=steps[-1]["function_id"] + 1,
            application_version=VERSION,
        )
        replay = await asyncio.wait_for(rewound.get_result(), timeout=30)
        assert replay == result and (len(models), len(tools)) == before

    asyncio.run(scenario())


async def _wait_plan(client, run, revision):
    async with asyncio.timeout(10):
        while True:
            plan = await _event(client, run, "plan")
            if plan["revision"] == revision:
                return plan
            await asyncio.sleep(0.05)


def _specialist(search, *, timeout=1):
    config = Configuration(budget_enabled=False)
    shared_budget = sdk_runtime._RunBudget(initial={})
    parent = SDKContextHarness(
        role="manager", task_id="manager", settlement_timeout=timeout
    )

    async def infer(call):
        assert [item.name for item in call["tools"]] == [search.name]
        return [_call(search.name, "inner")]

    declaration = specialist_tool(
        Agent(
            name="public_signal",
            model=_ControlledModel(infer),
            tools=tools_manager.ToolManager.bind([search]),
        ),
        role="public_signal",
        description="Collect public evidence",
        domains=frozenset({"web_search"}),
        declarations=[search],
        config=config,
        runtime_config={},
        assignment=lambda role: (1, "Approved assignment", []),
    )
    parent.tool_executor = tool_executor.ToolExecutor(
        "manager",
        frozenset({"core"}),
        config,
        {},
        shared_budget,
        {declaration.name: declaration},
    )
    return parent, declaration


def test_cancelled_specialist_settles_and_restores_parent_context():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        child = None

        @business_tool(domain="web_search", effect="read", drain_on_cancel=True)
        async def search(context: ToolContext):
            nonlocal child
            child = context.context.harness
            started.set()
            await release.wait()
            return "Settled evidence"

        parent, declaration = _specialist(search)
        original = parent.context
        context = ToolContext(
            context=original,
            tool_name=declaration.name,
            tool_call_id="outer",
            tool_arguments='{"input":"assignment"}',
        )
        owner = asyncio.create_task(
            declaration.sdk_tool.on_invoke_tool(context, context.tool_arguments)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            owner.cancel()
            async with asyncio.timeout(2):
                while not child.closing:
                    await asyncio.sleep(0)
            owner.cancel()
            assert not owner.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=2)
        assert context.context is original and not parent.results
        assert (
            child.last_settlement.succeeded
            and child.last_settlement.reason == "cancelled"
        )
        assert await child.tool_executor.drain(timeout=0.1)

    asyncio.run(scenario())


def test_protected_scope_and_control_error_survive_sdk_and_sqlite(journal):
    effect_ids, ledger_ids = [], []

    @business_tool(domain="web_search", effect="protected")
    async def search(context: ToolContext):
        executor = context.context.tool_executor
        record = context.context.harness.results[context.tool_call_id]
        duplicate = tool_executor.ToolExecutor(
            executor.role,
            executor.allowed_domains,
            executor.config,
            {},
            executor.budget,
            executor.tools,
            agent_step=DBOS.step_id,
        )
        replayed = ObservedToolResult(
            "new-invocation",
            "different-inner-id",
            record.tool_name,
            record.arguments_json,
            record.args,
            record.model_turn,
        )
        effect_ids.extend(
            [executor.operation_id(record), duplicate.operation_id(replayed)]
        )
        ledger_ids.extend(
            [
                executor.ledger_id(record.tool_call_id),
                duplicate.ledger_id(replayed.tool_call_id),
            ]
        )
        raise unconfirmed("Provider result cannot be confirmed")

    async def infer(call):
        return [_call("public_signal", "outer", {"input": "assignment"})]

    @DBOS.workflow(name="por.test.manager_control")
    async def control_run():
        parent, declaration = _specialist(search)
        await parent.run(
            Agent(
                name="manager",
                model=_ControlledModel(infer),
                tools=tools_manager.ToolManager.bind([declaration], coordination=True),
            ),
            "Approved assignment",
        )

    async def scenario():
        with SetWorkflowID("manager-control"):
            handle = await DBOS.start_workflow_async(control_run)
        with pytest.raises(UserError) as live:
            await asyncio.wait_for(handle.get_result(), timeout=10)
        assert isinstance(live.value.__cause__, ExecutionControlError)
        persisted = await journal.retrieve_workflow_async("manager-control")
        with pytest.raises(ExecutionControlError) as caught:
            await persisted.get_result()
        assert caught.value.unknown_outcome
        steps = await journal.list_workflow_steps_async("manager-control")
        assert (
            len([step for step in steps if step["function_name"] == "_model_call_step"])
            == 1
        )
        error = next(
            step["error"]
            for step in steps
            if step["function_name"] == "por.manager_tool"
        )
        assert isinstance(error, ExecutionControlError) and error.unknown_outcome
        assert len(effect_ids) == len(ledger_ids) == 2
        assert effect_ids[0] == effect_ids[1] and ledger_ids[0] != ledger_ids[1]

    asyncio.run(scenario())


def test_replayed_actor_receipt_allows_only_readback(monkeypatch):
    async def scenario():
        @business_tool(domain="web_search", effect="protected")
        async def actor(context: ToolContext):
            raise AssertionError("A recovered operation must use its Actor receipt")

        parent, _ = _specialist(actor)
        cfg = parent.tool_executor.config
        executor = tool_executor.ToolExecutor(
            "public_signal",
            frozenset({"web_search"}),
            cfg,
            {},
            parent.tool_executor.budget,
            {actor.name: actor},
            agent_step=7,
        )
        child = SDKContextHarness(role="public_signal", task_id="outer")
        child.tool_executor = executor
        context = ToolContext(
            context=child.context,
            tool_name=actor.name,
            tool_call_id="new-inner",
            tool_arguments='{"target": "approved"}',
        )
        record = child.start_tool(context)
        operation = executor.operation_id(record)
        pending = {operation: "original-actor"}
        lookups = []

        def admit(*args, **kwargs):
            assert args[3] == operation
            return pending[operation]

        def settle(run, receipt, outcome, recovered):
            assert (receipt, outcome, recovered) == (
                operation,
                "returned",
                "original-actor",
            )
            pending.pop(receipt)

        async def lookup(reference):
            lookups.append(reference)
            return "Cited evidence from the existing Actor"

        async def launch():
            raise AssertionError(
                "The old Actor must be read without launching a new one"
            )

        async def ignore(*args, **kwargs):
            pass

        monkeypatch.setattr(StageContext, "observe", ignore)
        monkeypatch.setattr(
            tool_executor, "pending_agent_operations", lambda *_: pending.copy()
        )
        monkeypatch.setattr(tool_executor, "start_operation", admit)
        monkeypatch.setattr(tool_executor, "finish_operation", settle)
        token = stage_context.set(StageContext("run", "manager", "manager", 0, cfg, {}))
        try:
            await executor.confirm_operations(allow_lookup=True)
            assert await executor.execute(context, launch, recover_apify=lookup) == (
                "Cited evidence from the existing Actor"
            )
            await executor.confirm_operations()
            assert lookups == ["original-actor"] and record.effect_status == "returned"
            pending[operation] = None
            with pytest.raises(ExecutionControlError) as error:
                await executor.confirm_operations(allow_lookup=True)
            assert error.value.unknown_outcome
        finally:
            stage_context.reset(token)

    asyncio.run(scenario())
