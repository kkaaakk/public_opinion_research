"""Manager acceptance with controlled providers and a real SQLite DBOS journal."""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager

import pytest
from agents import Agent, Model, function_tool
from agents.exceptions import UserError
from agents.items import ModelResponse
from agents.testing import assistant_message, function_call
from agents.tool_context import ToolContext
from agents.usage import Usage
from dbos import DBOS, DBOSClient, SetWorkflowID
from langchain_core.messages import HumanMessage
from sdk_model_support import install_inference
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from open_deep_research import budget
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.runtime import sdk_runtime, tool_executor
from open_deep_research.runtime.agent_tool import specialist_tool
from open_deep_research.runtime.sdk_context import ObservedToolResult, SDKContextHarness
from open_deep_research.state import (
    ApprovedBrief,
    ManagerResult,
    ResearchResult,
    RunState,
)
from open_deep_research.tools import business_tool, register_tool
from open_deep_research.tools import manager as tools_manager
from open_deep_research.web import durable, observations, run_data
from open_deep_research.web.run_data import RunJSON
from open_deep_research.workflow import (
    dbos_config,
    dbos_workflow,
    execution,
    manager,
    transactions,
)
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    StageContext,
    stage_context,
    unconfirmed,
)

VERSION = dbos_config.VERSION
BRIEF = "# Approved Brief\n\n## Scope\nEvaluate verifiable public and company evidence."
REPORT = "# Incident research\n\n## Evidence\nPublic and internal sources agree.\n\n## Response\nVerify the timeline before release."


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
    engine = create_engine(url)
    client = DBOSClient(system_database_engine=engine, serializer=RunJSON())
    monkeypatch.setattr(dbos_config, "native_client", lambda: client)
    for module in (dbos_workflow, durable, execution, transactions):
        monkeypatch.setattr(module, "domain_engine", lambda: engine)
    monkeypatch.setattr(durable, "native_client", lambda: client)
    monkeypatch.setattr(run_data, "db_time", lambda db: time.time())
    monkeypatch.setattr(run_data, "retry_generation", lambda db, run: 0)
    monkeypatch.setattr(sdk_runtime, "native_client", lambda: client)
    monkeypatch.setattr(dbos_workflow, "native_client", lambda: client)
    try:
        yield client
    finally:
        DBOS.destroy()
        client.destroy()
        engine.dispose()


def _request():
    return {
        "id": "manager-full",
        "owner": "alice",
        "session": "test-session",
        "cancel_requested": False,
        "reconciliation": None,
        "data": {
            "version": VERSION,
            "created": time.time(),
            "research_date": "2026-11-29",
            "config": {
                "configurable": {
                    "allow_clarification": True,
                    "budget_enabled": True,
                    "max_model_calls": 30,
                    "max_tool_calls": 4,
                    "max_search_calls": 4,
                    "research_model": "openai:controlled",
                    "final_report_model": "openai:report",
                }
            },
            "messages": [HumanMessage(content="Investigate the incident")],
            "initial_budget": {},
            "request": {},
            "run_seconds": 60,
            "approval_seconds": 40,
        },
    }


@pytest.fixture
def domain_facts(journal, monkeypatch):
    """Replace PostgreSQL-only ledgers. The SDK and native relay run as installed."""
    request = _request()
    models, tools, publications = {}, {}, []
    lock = threading.Lock()

    def begin(scope, workflow, executor, call, bounds, **_kwargs):
        with lock:
            budget.require_physical_model_budget(
                scope.config,
                scope.initial_usage,
                {"model_calls": len(models)},
                reserve_report=scope.reserve_report,
            )
            assert call not in models
            models[call] = None
            return call, bounds["output_tokens"]

    def admit(config, run, workflow, executor, call, name, search, *, internal=False):
        if internal:
            assert name == "get_research_result" and not search
            return "admitted"
        with lock:
            usage = {"tool_calls": len(tools), "search_calls": sum(tools.values())}
            if not budget.can_spend_tool_call(
                config, usage, {"tool_calls": 1, "search_calls": int(search)}
            ):
                return "rejected"
            assert call not in tools
            tools[call] = search
            return "admitted"

    def commit(scope, status, *, result=None, error=None):
        def publish():
            publications.append((scope.name, status))
            with transactions.domain_engine().begin() as db:
                transactions.stage_event(
                    db,
                    scope,
                    "step_" + {"running": "started"}.get(status, status),
                    **({"error_kind": error["kind"]} if error else {}),
                )
                if result:
                    transactions._stage_outputs(db, scope, result)
            return {"stage": scope.name, "status": status}

        return DBOS.run_step({"name": "por.commit_stage"}, publish)

    def read_request(run, owner=None, **kwargs):
        return {**request, "id": run}

    def current_usage(_run_id, initial, notes):
        actual = {}
        for receipt in list(models.values()):
            actual = budget.merge_budget_usage(actual, receipt)
        return budget.compose_run_usage(
            initial,
            actual,
            {"tool_calls": len(tools), "search_calls": sum(tools.values())},
            notes,
        )

    monkeypatch.setattr(dbos_workflow, "read_request", read_request)
    monkeypatch.setattr(durable, "read_request", read_request)
    monkeypatch.setattr(durable, "retry_generation", lambda db, run: 0)
    monkeypatch.setattr(durable, "db_time", lambda db: time.time())
    monkeypatch.setattr(
        durable,
        "model_bill",
        lambda db, run: (
            current_usage(run, {}, {}) | {"tool_calls": 0, "search_calls": 0},
            sum(item is None for item in models.values()),
            True,
        ),
    )
    monkeypatch.setattr(
        durable,
        "tool_ledger",
        lambda db, run: {"tool_calls": len(tools), "search_calls": sum(tools.values())},
    )
    monkeypatch.setattr(durable, "external_effects", lambda db, run: (False, False))
    monkeypatch.setattr(durable, "get_run_client", durable.RunClient)
    monkeypatch.setattr(durable, "validate_request", lambda req: None)
    monkeypatch.setattr(dbos_workflow, "_interaction_now", time.time)
    monkeypatch.setattr(dbos_workflow, "run_generation", lambda run: 0)
    monkeypatch.setattr(dbos_workflow, "commit_stage", commit)
    monkeypatch.setattr(budget, "start_model_attempt", begin)
    monkeypatch.setattr(
        budget,
        "finish_model_attempt",
        lambda run, call, receipt: models.update({call: receipt}),
    )
    monkeypatch.setattr(tool_executor, "admit_tool_call", admit)
    monkeypatch.setattr(tool_executor, "finish_tool_call", lambda *args: True)
    monkeypatch.setattr(
        tool_executor, "pending_agent_operations", lambda *args, **kwargs: {}
    )
    monkeypatch.setattr(manager, "physical_usage", current_usage)
    return request, models, tools, publications


def _call(name, call_id, arguments=None):
    return function_call(name, arguments or {}, call_id=call_id)


def _read_report(receipt, call_id):
    return _call("get_research_result", call_id, {
        "result_id": json.loads(receipt)["result_id"], "section": "markdown",
    })


def _review_call(call_id, *, complete=True, feedback=None):
    return _call(
        "report_agent",
        call_id,
        {
            "review": {
                "research_complete": complete,
                "confirmed_findings": ["Public dates corroborate the internal timeline."],
                "unresolved_claims": ["Reach is unverified."],
                "conflicts": [],
                "research_gaps": ["Representative sample only."],
            },
            "feedback": feedback,
        },
    )


def _evidence(task):
    return ResearchResult(
        report=f"{task} report with cited evidence [https://example.test/{task}]",
        findings=[f"Verified: {task}"],
        evidence_gaps=[],
    ).model_dump_json()


def _outputs(data):
    return {
        item["call_id"]: item["output"]
        for item in data
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    }


def _decision(report_id, *, approved=True):
    return ManagerResult(
        approved=approved, report_id=report_id, reason="Checked the complete candidate."
    ).model_dump_json()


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
    with SetWorkflowID(run + ":events"):
        await DBOS.start_workflow_async(dbos_workflow.events_workflow, run)
    with SetWorkflowID(run + ":finalize"):
        await DBOS.start_workflow_async(dbos_workflow.finalize_workflow, run)
    with SetWorkflowID(run):
        return await DBOS.start_workflow_async(dbos_workflow.run_workflow, run)


async def _delivered(journal, run, generation=0):
    async with asyncio.timeout(10):
        while True:
            delivery = await journal.get_event_async(run + ":events", "delivery", 0)
            if (
                delivery
                and delivery.get("terminal")
                and delivery["generation"] == generation
            ):
                return delivery
            await asyncio.sleep(0.05)


def test_approved_manager_rebuilds_committed_tool_results(journal, domain_facts, monkeypatch):
    _, models, tools, publications = domain_facts
    contexts = {}

    async def scenario():
        parallel_started = asyncio.Event()
        plan_calls = report_calls = 0
        approved_candidate = None

        @business_tool(domain="web_search", effect="read")
        async def web_search(context: ToolContext, query: str) -> str:
            contexts[query] = context.context
            if query == "left":
                context.context.harness._offloaded["left-only"] = "left-only marker"
            if query in {"left", "right"}:
                if {"left", "right", "company"} <= contexts.keys():
                    parallel_started.set()
                await asyncio.wait_for(parallel_started.wait(), timeout=4)
            return f"Public evidence for {query} [https://example.test/news]"

        @business_tool(domain="rag", effect="idempotent")
        async def rag_search(context: ToolContext, query: str) -> str:
            contexts[query] = context.context
            if {"left", "right", "company"} <= contexts.keys():
                parallel_started.set()
            await asyncio.wait_for(parallel_started.wait(), timeout=4)
            return "Internal timeline [SOURCE: handbook.md]"

        async def get_tools(config):
            return [web_search, rag_search]

        monkeypatch.setattr(tools_manager, "get_all_tools", get_tools)

        async def infer(ref, call):
            nonlocal plan_calls, report_calls, approved_candidate
            prompt = call.get("system_instructions") or ""
            data = call["input"]
            rendered = f"{prompt} {data}"
            if ref == "openai:report":
                assert {tool.name for tool in call["tools"]} == {"get_research_result", "get_history", "get_tool_result"}
                assert all(text in rendered for text in ("Edited Brief", "timeline report", "company report", "Reach is unverified.", "risk assessment", "response strategy"))
                report_calls += 1
                if report_calls == 2:
                    assert REPORT in rendered and "Add owners and timing" in rendered
                    return REPORT + "\nAssign a response owner within 24 hours."
                return REPORT
            if "You prepare enterprise public-opinion research" in rendered:
                plan_calls += 1
                if plan_calls == 1:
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
            outputs = _outputs(data)
            if prompt.startswith(manager.MANAGER_PROMPT):
                assert {tool.name for tool in call["tools"]} == {"public_signal", "internal_knowledge", "report_agent", "get_research_result", "get_history", "get_tool_result"}
                assert call["output_schema"].name() == "ManagerResult"
                if not outputs:
                    return [
                        _review_call("too-early", complete=False),
                        _call("public_signal", "public-left", {"task": "left"}),
                        _call("public_signal", "public-right", {"task": "right"}),
                        _call("internal_knowledge", "internal", {"task": "company"}),
                    ]
                if "public-gap" not in outputs:
                    assert "completed Review" in outputs["too-early"]
                    for key in ("public-left", "public-right", "internal"):
                        result = json.loads(outputs[key])
                        assert result["evidence_collected"] and result["result_id"].startswith("RESEARCH_")
                        assert "report" not in result
                    return [_call("public_signal", "public-gap", {"task": "timeline"})]
                if "draft" not in outputs:
                    assert json.loads(outputs["public-gap"])["summary"] == ["Verified: timeline"]
                    assert "Current report_id: none" in prompt
                    return [_review_call("draft")]
                first = json.loads(outputs["draft"])
                assert "markdown" not in first
                if "read-draft" not in outputs:
                    return [_read_report(outputs["draft"], "read-draft")]
                assert json.loads(outputs["read-draft"])["content"] == REPORT
                if "revision" not in outputs:
                    assert first["result_id"] in prompt
                    return [_review_call("revision", feedback="Add owners and timing")]
                revised = json.loads(outputs["revision"])
                assert "markdown" not in revised
                assert revised["result_id"] != first["result_id"] and revised["result_id"] in prompt
                assert revised["research_version"] == first["research_version"]
                if "read-revision" not in outputs:
                    return [_read_report(outputs["revision"], "read-revision")]
                body = json.loads(outputs["read-revision"])["content"]
                assert body.startswith(REPORT) and "24 hours" in body
                approved_candidate = (revised["result_id"], body, revised["research_version"])
                return _decision(revised["result_id"])

            assert call["output_schema"].name() == "ResearchResult"
            task = prompt.split("Manager's current evidence assignment:\n", 1)[1].splitlines()[0]
            if task == "timeline":
                assert "left report" in prompt and "right report" in prompt
                assert "company report" not in prompt
                if len(outputs) == 1:
                    return [_call("web_search", "over-budget", {"query": "extra search"})]
                if outputs:
                    assert "tool or search budget exhausted" in outputs["over-budget"]
            if outputs:
                return _evidence(task)
            name = "rag_search" if task == "company" else "web_search"
            assert {tool.name for tool in call["tools"]} == {name, "get_research_result", "get_history", "get_tool_result"}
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
        assert result["report_approval"]["report_id"] == approved_candidate[0]
        assert result["report_approval"]["approved"] is True
        assert result["review"]["research_version"] == approved_candidate[2]
        assert (plan_calls, report_calls) == (2, 2)
        assert set(contexts) == {"left", "right", "company", "timeline"}
        left, right = contexts["left"], contexts["right"]
        assert left is not right and left.tool_executor is not right.tool_executor
        assert left.tool_executor.budget is right.tool_executor.budget
        assert (
            left.harness._offloaded["left-only"] == "left-only marker"
            and not right.harness._offloaded
        )
        assert (
            left.harness.last_settlement.succeeded
            and right.harness.last_settlement.succeeded
        )
        snapshot = durable.RunClient().get(run, "alice")
        assert snapshot["usage"]["model_calls"] == len(models)
        assert snapshot["usage"]["tool_calls"] == len(tools) == 4

        steps = await journal.list_workflow_steps_async(run)
        names = [step["function_name"] for step in steps]
        assert names.count("por.manager_tool") == 9
        assert names.count("_model_call_step") == 7
        stored = [
            step["output"]["record"]["observation"]
            for step in steps
            if step["function_name"] == "por.manager_tool"
            and step["output"]["record"]["tool_call_id"] == "revision"
        ]
        assert len(stored) == 1
        assert (stored[0]["id"], stored[0]["markdown"], stored[0]["review"]["research_version"]) == approved_candidate
        assert stored[0]["review"] == result["review"]
        assert "por.agent_tool" not in names
        assert ("deliver_report", "completed") in publications
        delivery = await _delivered(journal, run)
        events = await asyncio.to_thread(
            durable.RunClient().read_events, run, "alice", 0, 300
        )
        assert [item["type"] for item in events[-2:]] == ["run_status", "done"]
        assert events[-1]["status"] == "completed"
        reports = observations.stage_results(journal, run, VERSION)["role_reports"]
        assert len(reports) == 4 and len({item["stage_id"] for item in reports}) == 4
        left_and_right = [
            event
            for event in events
            if event.get("event") == "tool_result"
            and event.get("tool_call_id") == "shared-inner-id"
        ]
        assert len(left_and_right) == 4
        assert len({event["invocation_id"] for event in left_and_right}) == 4
        cursor = events[-4]["seq"]
        assert durable.RunClient().read_events(run, "alice", cursor) == events[-3:]
        before = (len(models), len(tools))
        rewound = await journal.rewind_workflow_async(
            run,
            start_step=steps[-1]["function_id"] + 1,
            application_version=VERSION,
        )
        replay = await asyncio.wait_for(rewound.get_result(), timeout=30)
        assert replay == result and (len(models), len(tools)) == before
        assert await journal.get_event_async(run + ":events", "delivery", 0) == delivery
        assert not [
            wf
            for wf in journal.list_workflows(workflow_id_prefix=run)
            if wf.name not in {"por.run", "por.events", "por.finalize"}
        ]

    asyncio.run(scenario())


def test_manager_can_deliver_using_its_reserved_final_calls(journal, domain_facts, monkeypatch):
    request, models, tools, _ = domain_facts
    request["data"]["config"]["configurable"].update(
        max_model_calls=8, enabled_business_agents=["public_signal"],
    )

    @business_tool(domain="web_search", effect="read")
    async def web_search(context: ToolContext, query: str) -> str:
        return f"Official evidence for {query}"

    async def catalog(_config):
        return [web_search]

    async def infer(ref, call):
        prompt = call.get("system_instructions") or ""
        if ref == "openai:report":
            assert len(models) == 6
            assert not call["tools"] and "Produce the complete Markdown report now" in prompt
            return REPORT
        if "You prepare enterprise public-opinion research" in str(call["input"]):
            return json.dumps({"action": "ready", "questions": [], "brief_md": BRIEF})
        outputs = _outputs(call["input"])
        if not prompt.startswith(manager.MANAGER_PROMPT):
            return _evidence("recall") if outputs else [_call("web_search", "search", {"query": "recall"})]
        if not outputs:
            return [_call("public_signal", "public", {"task": "Verify the recall"})]
        if "draft" not in outputs:
            assert "Model calls outside the delivery reserve: 0." in prompt
            return [_review_call("draft")]
        if "read-draft" not in outputs:
            return [_read_report(outputs["draft"], "read-draft")]
        return _decision(json.loads(outputs["draft"])["result_id"])

    async def scenario():
        run = "manager-tight-budget"
        handle = await _start(run)
        plan = await _event(journal, run, "plan")
        await journal.send_async(
            run, {"owner": "alice", "version": plan["version"], "decision": "approve"},
            topic="approval",
        )
        result = await asyncio.wait_for(handle.get_result(), 20)
        await _delivered(journal, run)
        assert result["report_approval"]["approved"]
        assert len(models) == 8 and len(tools) == 1
        assert durable.RunClient().get(run, "alice")["usage"]["model_calls"] == 8

    monkeypatch.setattr(tools_manager, "get_all_tools", catalog)
    _install_model(monkeypatch, infer)
    asyncio.run(scenario())


async def _wait_plan(client, run, revision):
    async with asyncio.timeout(10):
        while True:
            plan = await _event(client, run, "plan")
            if plan["revision"] == revision:
                return plan
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("case", ["missing", "declined", "wrong-id", "malformed", "invalid-markdown", "stale", "unread"])
def test_native_delivery_fails_closed(journal, domain_facts, monkeypatch, case):
    request, _, _, _ = domain_facts
    request["data"]["config"]["configurable"]["enabled_business_agents"] = ["public_signal"]

    @business_tool(domain="web_search", effect="read")
    async def web_search(context: ToolContext, query: str) -> str:
        return f"Official notice for {query} [https://example.test/notice]"

    async def get_tools(_config):
        return [web_search]

    async def infer(ref, call):
        prompt = call.get("system_instructions") or ""
        input_items = call["input"]
        if "You prepare enterprise public-opinion research" in str(input_items):
            return json.dumps({"action": "ready", "questions": [], "brief_md": BRIEF})
        if ref == "openai:report":
            if case == "stale" and "revise with the prior evidence" in prompt:
                assert "first report" in prompt and "new evidence report" not in prompt
            return "# One heading\nInsufficient." if case == "invalid-markdown" else REPORT
        outputs = _outputs(input_items)
        if not prompt.startswith(manager.MANAGER_PROMPT):
            task = prompt.split("Manager's current evidence assignment:\n", 1)[1].splitlines()[0]
            return _evidence(task) if outputs else [_call("web_search", task, {"query": task})]
        if case == "missing":
            return _decision("no-candidate")
        if not outputs:
            return [_call("public_signal", "initial", {"task": "first"})]
        if "draft" not in outputs:
            return [_review_call("draft")]
        if case == "invalid-markdown":
            assert "substantive Markdown" in outputs["draft"]
            return _decision("invalid-draft")
        report_id = json.loads(outputs["draft"])["result_id"]
        if case == "stale":
            if "sibling" not in outputs:
                return [
                    _review_call("sibling", feedback="revise with the prior evidence"),
                    _call("public_signal", "new", {"task": "new evidence"}),
                ]
            assert "Current report_id: none." in prompt
            return _decision(json.loads(outputs["sibling"])["result_id"])
        if case == "malformed":
            return '{"approved": "true"}'
        return _decision("wrong-id" if case == "wrong-id" else report_id, approved=case != "declined")

    async def scenario():
        run = "manager-invalid-" + case
        handle = await _start(run)
        plan = await _event(journal, run, "plan")
        await journal.send_async(
            run, {"owner": "alice", "version": plan["version"], "decision": "approve"},
            topic="approval",
        )
        with pytest.raises(ModelOutputError):
            await asyncio.wait_for(handle.get_result(), 15)
        await _delivered(journal, run)
        assert await journal.get_event_async(run, "report", 0) is None
        failure = await journal.get_event_async(run, "failure", 0)
        assert failure["invalid_model_output"]
        view = durable.RunClient().outcome(run)
        assert view["status"] == "failed" and not view["report"]
        events = durable.RunClient().read_events(run, "alice", 0, 1000)
        assert not any(event["type"] == "report" for event in events)
        assert events[-1]["type"] == "done" and events[-1]["status"] == "failed"

    monkeypatch.setattr(tools_manager, "get_all_tools", get_tools)
    _install_model(monkeypatch, infer)
    asyncio.run(scenario())


def _specialist(search, *, timeout=1):
    config = Configuration(budget_enabled=False)
    shared_budget = sdk_runtime.RunBudget(initial={})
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
        parameters=manager.ResearchAssignment,
        assignment=lambda _params, _usage: ("Approved assignment", None, None),
    )
    parent.tool_executor = tool_executor.ToolExecutor(
        "manager",
        frozenset({"core"}),
        config,
        {},
        shared_budget,
        {declaration.name: declaration},
        coordination=DBOS.workflow_id is not None,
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
            tool_arguments='{"task":"assignment"}',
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
        return [_call("public_signal", "outer", {"task": "assignment"})]

    @DBOS.workflow(name="por.test.manager_control")
    async def control_run():
        parent, declaration = _specialist(search)
        await parent.run(
            Agent(
                name="manager",
                model=_ControlledModel(infer),
                tools=tools_manager.ToolManager.bind([declaration]),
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
            tool_executor, "pending_agent_operations", lambda *_, **__: pending.copy()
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


def test_finalizer_drains_active_specialist_before_cancelled_sse(
    journal, domain_facts, monkeypatch
):
    request, _, _, _ = domain_facts
    request["data"]["config"]["configurable"]["enabled_business_agents"] = [
        "public_signal"
    ]

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        @business_tool(domain="web_search", effect="read", drain_on_cancel=True)
        async def web_search(context: ToolContext):
            started.set()
            await release.wait()
            return "Evidence received before local settlement"

        async def catalog(_config):
            return [web_search]

        async def infer(ref, call):
            prompt = call.get("system_instructions") or ""
            if "You prepare enterprise public-opinion research" in str(call["input"]):
                return json.dumps(
                    {"action": "ready", "questions": [], "brief_md": BRIEF}
                )
            if prompt.startswith(manager.MANAGER_PROMPT):
                return [_call("public_signal", "public", {"task": "investigate"})]
            return [_call("web_search", "in-flight")]

        monkeypatch.setattr(tools_manager, "get_all_tools", catalog)
        _install_model(monkeypatch, infer)
        run = "manager-cancel"
        handle = await _start(run)
        plan = await _event(journal, run, "plan")
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": plan["version"],
                "decision": "approve",
            },
            topic="approval",
        )
        try:
            await asyncio.wait_for(started.wait(), 10)
            async with asyncio.timeout(6):
                while not any(
                    event.get("tool_call_id") == "in-flight"
                    for event in durable.RunClient().read_events(run, "alice", 0)
                ):
                    await asyncio.sleep(0.05)
            request["cancel_requested"] = True
            await journal.send_async(run + ":finalize", "cancel", topic="finalize")
            async with asyncio.timeout(7):
                while (await handle.get_status()).status != "CANCELLED":
                    await asyncio.sleep(0.05)
            live = await journal.get_event_async(run + ":events", "delivery", 0)
            assert live and not live.get("terminal")
        finally:
            release.set()
        await _delivered(journal, run)
        frames = durable.RunClient().read_events(run, "alice", 0)
        assert frames[-1]["type"] == "done" and frames[-1]["status"] == "cancelled"
        assert sum(event["type"] == "done" for event in frames) == 1
        assert any(
            event.get("stage") == "settlement" and event.get("role") == "public_signal"
            for event in frames[:-1]
        )

    asyncio.run(scenario())


def test_accept_rejects_stale_report_from_parallel_evidence_batch(monkeypatch):
    state = RunState(ApprovedBrief(BRIEF, "brief-version"))
    research = manager._ManagerResearch(state, {}, {})
    harness = SDKContextHarness(role="manager", task_id="test")
    publications = []
    monkeypatch.setattr(manager, "publish_manager_result", publications.extend)

    def record(call_id, role, turn, artifact):
        return ObservedToolResult(
            "manager", call_id, role, "{}", {}, turn,
            status="succeeded", observation=artifact,
        )

    def research_record(call_id, turn):
        return record(call_id, "public_signal", turn, {
            "id": "RESEARCH_" + call_id, "role": "public_signal", "task": call_id,
            "evidence_collected": True, "result": json.loads(_evidence(call_id)),
        })

    async def scenario():
        token = stage_context.set(
            StageContext("run", "manager", "manager_research", 0, research.options, {})
        )
        try:
            harness.results["first"] = research_record("first", 1)
            await research._accept(harness)
            review = manager.ReportAssignment.model_validate_json(_review_call("review").arguments).review
            reviewed = {"research_version": state.research_version, "conclusion": review.model_dump()}
            candidate = {"id": "FIRST", "markdown": REPORT, "review": reviewed}
            harness.results["draft"] = record("draft", "report_agent", 2, candidate)
            await research._accept(harness)
            assert state.report and state.report.id == "FIRST"
            assert harness.protected_tool_call_id == "draft"
            state.report_approval = ManagerResult(approved=True, report_id="FIRST", reason="Reviewed")
            harness.results["a-stale"] = record("a-stale", "report_agent", 3, dict(candidate, id="STALE"))
            harness.results["z-new"] = research_record("z-new", 3)
            await research._accept(harness)
            await research._accept(harness)
            assert state.report is state.review is state.report_approval is None
            assert harness.protected_tool_call_id is None
            assert list(state.research_results) == ["first", "z-new"]
            assert reviewed["research_version"] != state.research_version
            assert len(publications) == 4
        finally:
            stage_context.reset(token)

    asyncio.run(scenario())


def test_root_retry_reexecutes_failed_specialist_but_reads_existing_actor(
    journal,
    domain_facts,
    monkeypatch,
):
    request, model_bills, tool_bills, _ = domain_facts
    request["data"]["config"]["configurable"]["enabled_business_agents"] = [
        "public_signal"
    ]
    generation = 0
    launches, lookups, pending = [], [], {}
    child_entries = 0

    monkeypatch.setattr(dbos_workflow, "run_generation", lambda run: generation)
    monkeypatch.setattr(run_data, "retry_generation", lambda db, run: generation)
    monkeypatch.setattr(durable, "retry_generation", lambda db, run: generation)

    async def launch():
        launches.append("actor-1")
        return "Cited evidence"

    async def lookup(reference):
        lookups.append(reference)
        return "Cited evidence"

    @function_tool(name_override="web_search", failure_error_function=None)
    async def actor(context: ToolContext):
        """Get evidence from the controlled Actor."""
        return await context.context.tool_executor.execute(
            context, launch, recover_apify=lookup
        )

    async def catalog(_config):
        return [register_tool(actor, domain="web_search", effect="protected")]

    def begin_operation(run, workflow, executor, operation, *args, agent_step):
        assert agent_step is not None
        return pending.get(operation)

    def finish_operation(run, operation, outcome, reference=None):
        assert outcome == "returned"
        pending[operation] = reference or launches[-1]

    monkeypatch.setattr(tools_manager, "get_all_tools", catalog)
    monkeypatch.setattr(tool_executor, "start_operation", begin_operation)
    monkeypatch.setattr(tool_executor, "finish_operation", finish_operation)
    monkeypatch.setattr(
        tool_executor,
        "pending_agent_operations",
        lambda *_, include_returned: (dict(pending) if include_returned else {}),
    )

    async def infer(ref, call):
        nonlocal child_entries
        prompt = call.get("system_instructions") or ""
        data = call["input"]
        if ref == "openai:report":
            return REPORT
        if "You prepare enterprise public-opinion research" in str(data):
            return json.dumps({"action": "ready", "questions": [], "brief_md": BRIEF})
        outputs = [
            item
            for item in data
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        if prompt.startswith(manager.MANAGER_PROMPT):
            if not outputs:
                return [
                    _call("public_signal", "outer", {"task": "check original actor"})
                ]
            by_call = {item["call_id"]: item["output"] for item in outputs}
            if "draft" not in by_call:
                return [_review_call("draft")]
            if "read-draft" not in by_call:
                return [_read_report(by_call["draft"], "read-draft")]
            return _decision(json.loads(by_call["draft"])["result_id"])
        if not outputs:
            child_entries += 1
            return [_call("web_search", f"child-{child_entries}")]
        if child_entries == 1:
            raise RuntimeError(
                "Controlled failure after the original Actor was returned"
            )
        return _evidence("original Actor")

    _install_model(monkeypatch, infer)

    async def scenario():
        nonlocal generation
        run = "manager-retry-actor"
        handle = await _start(run)
        plan = await _event(journal, run, "plan")
        await journal.send_async(
            run,
            {
                "owner": "alice",
                "version": plan["version"],
                "decision": "approve",
            },
            topic="approval",
        )
        with pytest.raises(Exception):
            await asyncio.wait_for(handle.get_result(), 20)
        failed = await _delivered(journal, run)
        assert launches == ["actor-1"] and not lookups
        assert len(tool_bills) == 1 and child_entries == 1
        facts = journal.list_workflows(workflow_ids=[run], load_input=False)[0]
        assert facts.status == "ERROR"
        steps = journal.list_workflow_steps(run)
        target = dbos_workflow.failure_target(facts, steps)
        cut = next(
            step for step in steps if step["function_id"] == target["start_step"]
        )
        assert cut["function_name"] == "por.manager_tool" and cut["error"] is not None
        model_count = len(model_bills)

        generation = 1
        with SetWorkflowID(run + ":finalize:1"):
            await DBOS.start_workflow_async(
                dbos_workflow.finalize_workflow, run, 1, target
            )
        delivery = await _delivered(journal, run, generation=1)
        assert delivery["offset"] > failed["offset"]
        assert launches == lookups == ["actor-1"] and child_entries == 2
        assert len(tool_bills) == 2 and len(pending) == 1
        assert len(model_bills) > model_count
        rows = durable.RunClient().read_events(run, "alice", failed["offset"], 300)
        assert rows[-1]["type"] == "done" and rows[-1]["status"] == "completed"
        assert any(row["type"] == "retry_started" for row in rows)
        assert sum(row["type"] == "agent_report" for row in rows) == 1

    asyncio.run(scenario())
