"""Manager acceptance with controlled providers and a real SQLite DBOS journal."""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from uuid import uuid4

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
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from open_deep_research import budget
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.runtime import (
    agent_memory,
    sdk_context,
    sdk_runtime,
    tool_executor,
)
from open_deep_research.runtime.agent_tool import specialist_tool
from open_deep_research.runtime.sdk_context import ObservedToolResult, SDKContextHarness
from open_deep_research.state import (
    ApprovedBrief,
    ManagerResult,
    ResearchResult,
    RunState,
)
from open_deep_research.tools import business_tool
from open_deep_research.tools import manager as tools_manager
from open_deep_research.web import durable, observations, run_data
from open_deep_research.web.run_data import RunConflict, RunJSON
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
    pending_tools = set()
    lock = threading.Lock()
    stored = {}

    def save_memory(run, role, ref, value):
        with lock:
            assert stored.setdefault((run, role, ref), value) == value

    monkeypatch.setattr(agent_memory, "_save", save_memory)
    monkeypatch.setattr(agent_memory, "_load", lambda run, role, ref: stored.get((run, role, ref)))

    def begin(scope, workflow, executor):
        with lock:
            execution.require_no_cancellation(request)
            usage = current_usage(None, scope.run_id, lock=False)
            budget.BudgetManager.require_available(scope.config, usage, budget.MODEL_LIMITS)
            call = uuid4().hex
            models[call] = None
            return call

    def admit(scope, workflow, executor, name, *, search, internal):
        call = uuid4().hex
        with lock:
            execution.require_no_cancellation(request)
            if internal:
                assert name == "get_research_result" and not search
            else:
                usage = current_usage(None, scope.run_id)
                fields = budget.TOOL_LIMITS if search else ("tool_calls",)
                budget.BudgetManager.require_available(scope.config, usage, fields)
                tools[call] = search
            pending_tools.add(call)
            return call

    def settle_tool(_run, call, _status):
        with lock:
            pending_tools.discard(call)
        return True

    def has_unsettled_calls(_db, _run):
        with lock:
            return bool(pending_tools) or any(receipt is None for receipt in models.values())

    def commit(scope, status, *, report=None, error=None):
        def publish():
            publications.append((scope.name, status))
            with transactions.domain_engine().begin() as db:
                transactions.stage_event(
                    db,
                    scope,
                    "step_" + {"running": "started"}.get(status, status),
                    **({"error_kind": error["kind"]} if error else {}),
                )
                if report is not None:
                    transactions.stage_event(db, scope, "report", content=report)
            return {"stage": scope.name, "status": status}

        return DBOS.run_step({"name": "por.commit_stage"}, publish)

    def read_request(run, owner=None, **kwargs):
        return {**request, "id": run}

    def current_usage(_db, _run_id, *, lock=False):
        usage = budget.empty_budget_usage()
        for receipt in list(models.values()):
            usage = budget.merge_budget_usage(usage, receipt)
        return dict(
            usage, model_calls=len(models), tool_calls=len(tools), search_calls=sum(tools.values()),
            usage_complete=all(item and item["usage_complete"] for item in models.values()),
        )

    monkeypatch.setattr(dbos_workflow, "read_request", read_request)
    monkeypatch.setattr(durable, "read_request", read_request)
    monkeypatch.setattr(execution, "read_request", read_request)
    monkeypatch.setattr(durable, "retry_generation", lambda db, run: 0)
    monkeypatch.setattr(durable, "db_time", lambda db: time.time())
    monkeypatch.setattr(durable, "get_run_client", durable.RunClient)
    monkeypatch.setattr(durable, "validate_request", lambda req: None)
    monkeypatch.setattr(dbos_workflow, "_interaction_now", time.time)
    monkeypatch.setattr(dbos_workflow, "run_generation", lambda run: 0)
    monkeypatch.setattr(transactions, "retry_generation", lambda db, run: dbos_workflow.run_generation(run))
    monkeypatch.setattr(dbos_workflow, "commit_stage", commit)
    monkeypatch.setattr(budget.BudgetManager, "admit_model", begin)
    monkeypatch.setattr(
        budget.BudgetManager, "_settle_model",
        lambda run, call, status, receipt: models.update({call: receipt}),
    )
    monkeypatch.setattr(budget.BudgetManager, "admit_tool", admit)
    monkeypatch.setattr(budget.BudgetManager, "admit_agent", lambda *_: execution.require_no_cancellation(request))
    monkeypatch.setattr(budget.BudgetManager, "settle_tool", settle_tool)
    monkeypatch.setattr(budget.BudgetManager, "has_unsettled_calls", has_unsettled_calls)
    monkeypatch.setattr(budget.BudgetManager, "get_usage", current_usage)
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
    with SetWorkflowID(run + ":lifecycle"):
        await DBOS.start_workflow_async(dbos_workflow.lifecycle_workflow, run)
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


@pytest.fixture
def hold_first_interaction(monkeypatch):
    reached, release = threading.Event(), threading.Event()
    receive = dbos_workflow.receive_interaction

    async def hold(topic, owner, interaction):
        reached.set()
        assert await asyncio.to_thread(release.wait, 15)
        return await receive(topic, owner, interaction)

    monkeypatch.setattr(dbos_workflow, "receive_interaction", hold)
    yield reached, release
    release.set()


async def _waiting_interaction(journal, run, event, phase, ready):
    async with asyncio.timeout(10):
        while True:
            if await journal.get_event_async(run, "phase", 0) == phase:
                value = await journal.get_event_async(run, event, 0)
                if value is not None and ready(value):
                    return value
            await asyncio.sleep(0.05)


def _mailbox(store, run):
    with store.engine.connect() as db:
        rows = db.execute(
            text("SELECT message_uuid, consumed FROM notifications WHERE destination_uuid=:run"),
            {"run": run},
        ).all()
    return {message_id: bool(consumed) for message_id, consumed in rows}


def _human_message_id(run, key):
    key_hash = run_data.digest(dict(run_id=run, owner="alice", key=key))
    return f"human:{key_hash}::{run}"


def test_native_clarification_deduplicates_before_and_after_consumption(
    journal, domain_facts, hold_first_interaction, monkeypatch,
):
    reached, release = hold_first_interaction
    prompts = []

    async def infer(request):
        prompts.append(request.prompt)
        if len(prompts) <= 2:
            return json.dumps(dict(
                action="ask_user", brief_md="",
                questions=[dict(id="market", text="Which market?", kind="text", options=[])],
            ))
        return json.dumps(dict(action="ready", questions=[], brief_md=BRIEF))

    async def scenario():
        run = "human-clarification"
        handle = await _start(run)
        store = durable.RunClient()
        assert await asyncio.to_thread(reached.wait, 10)
        first = await _event(journal, run, "clarification")
        args = run, "alice", first["version"], {"market": "First market"}
        await asyncio.gather(*(
            asyncio.to_thread(store.clarify, *args, key="round-one") for _ in range(2)
        ))
        message_id = _human_message_id(run, "round-one")
        assert _mailbox(store, run) == {message_id: False}
        await asyncio.to_thread(store.clarify, *args, key="queued-old-round")
        release.set()

        second = await _waiting_interaction(
            journal, run, "clarification", "awaiting_clarification", lambda value: value["round"] == 2,
        )
        assert first["version"] != second["version"]
        with pytest.raises(RunConflict, match="version changed"):
            await asyncio.to_thread(store.clarify, *args, key="round-one")
        second_args = run, "alice", second["version"], {"market": "Second market"}
        await asyncio.to_thread(store.clarify, *second_args, key="round-one")
        states = _mailbox(store, run)
        assert states[message_id] is True and len(states) == 2
        await asyncio.to_thread(store.clarify, *second_args, key="round-two")
        plan = await _waiting_interaction(journal, run, "plan", "awaiting_approval", lambda _: True)
        assert len(prompts) == 3 and "Second market" in prompts[-1]
        assert prompts[-1].count("First market") == 1

        args = run, "alice", plan["version"], "reject"
        await asyncio.to_thread(store.approve, *args, key="round-one")
        assert len(_mailbox(store, run)) == 3
        await asyncio.to_thread(store.approve, *args, key="reject")
        assert await asyncio.wait_for(handle.get_result(), 10) == {"approval": "reject"}
        await _delivered(journal, run)
        steps = await journal.list_workflow_steps_async(run)
        (reject_step,) = [
            step for step in steps
            if step["function_name"] == "DBOS.recv"
            and (step["output"] or {}).get("decision") == "reject"
        ]
        consumed = _mailbox(store, run)
        replay = await journal.rewind_workflow_async(
            run, start_step=reject_step["function_id"] + 1, application_version=VERSION,
        )
        assert await asyncio.wait_for(replay.get_result(), 10) == {"approval": "reject"}
        assert len(prompts) == 3 and _mailbox(store, run) == consumed

        other_run = "human-other-run"
        other = await _start(other_run)
        other_plan = await _waiting_interaction(
            journal, other_run, "plan", "awaiting_approval", lambda _: True,
        )
        await asyncio.to_thread(
            store.approve, other_run, "alice", other_plan["version"], "reject", key="reject",
        )
        assert await asyncio.wait_for(other.get_result(), 10) == {"approval": "reject"}
        assert _mailbox(store, other_run) == {_human_message_id(other_run, "reject"): True}

    install_inference(monkeypatch, infer)
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["queued-stale", "failed-resend", "failed-queued"])
def test_native_brief_commands_preserve_version_and_failed_revision_identity(
    journal, domain_facts, hold_first_interaction, monkeypatch, mode,
):
    _, models, _, _ = domain_facts
    reached, release = hold_first_interaction
    feedback_seen = []

    async def infer(request):
        if request.schema_name == "PlanDecision":
            return json.dumps(dict(action="ready", questions=[], brief_md=BRIEF))
        assert request.schema_name == "BriefRevision"
        feedback = json.loads(request.messages[1]["content"])["feedback"]
        feedback_seen.append(feedback)
        if mode != "queued-stale" and len(feedback_seen) == 1:
            raise RuntimeError("Scripted provider failure")
        return json.dumps(dict(brief_md=BRIEF + "\n" + feedback))

    async def scenario():
        run = "human-revision-" + mode
        handle = await _start(run)
        store = durable.RunClient()
        assert await asyncio.to_thread(reached.wait, 10)
        first = await _event(journal, run, "plan")
        assert first["revision"] == 1

        async def revise(key, feedback):
            return await asyncio.to_thread(
                store.approve, run, "alice", first["version"], "revise", key=key, feedback=feedback,
            )

        await revise("first", "First attempt.")
        if mode != "failed-resend":
            await revise("second", "Second attempt.")
            await asyncio.to_thread(store.approve, run, "alice", first["version"], "approve", key="stale")
        release.set()
        if mode == "failed-resend":
            failed = await _waiting_interaction(
                journal, run, "plan", "awaiting_approval", lambda value: value["ai_revision"]["error"],
            )
            assert (failed["brief"], failed["version"], failed["revision"]) == (BRIEF, first["version"], 1)
            assert failed["ai_revision"] == {"used": 0, "error": "model_error"}
            await revise("first", "First attempt.")
            assert _mailbox(store, run) == {_human_message_id(run, "first"): True}
            await revise("second", "Second attempt.")

        revised = await _waiting_interaction(
            journal, run, "plan", "awaiting_approval", lambda value: value["revision"] == 2,
        )
        expected = ["First attempt."] if mode == "queued-stale" else ["First attempt.", "Second attempt."]
        assert feedback_seen == expected and len(models) == 1 + len(expected)
        assert revised["brief"].endswith(expected[-1]) and revised["version"] != first["version"]
        assert revised["ai_revision"]["used"] == 1 and revised["expires_at"] == first["expires_at"]
        assert await journal.get_event_async(run, "brief_locked", 0) is None
        await asyncio.to_thread(store.approve, run, "alice", revised["version"], "reject", key="reject")
        assert await asyncio.wait_for(handle.get_result(), 10) == {"approval": "reject"}
        if mode != "failed-resend":
            steps = await journal.list_workflow_steps_async(run)
            assert any(
                step["function_name"] == "DBOS.recv"
                and (step["output"] or {}).get("decision") == "approve"
                for step in steps
            )
            assert await journal.get_event_async(run, "brief_locked", 0) is None

    install_inference(monkeypatch, infer)
    asyncio.run(scenario())


@pytest.mark.parametrize("during_revision", [False, True])
def test_native_approval_expiry_rejects_queued_commands_and_late_revision_results(
    journal, domain_facts, hold_first_interaction, monkeypatch, during_revision,
):
    _, models, _, _ = domain_facts
    reached, release = hold_first_interaction
    clock_offset = 0
    monkeypatch.setattr(dbos_workflow, "_interaction_now", lambda: time.time() + clock_offset)

    async def infer(request):
        nonlocal clock_offset
        if request.schema_name == "PlanDecision":
            return json.dumps(dict(action="ready", questions=[], brief_md=BRIEF))
        assert during_revision and request.schema_name == "BriefRevision"
        clock_offset = 60
        return json.dumps(dict(brief_md=BRIEF + "\nLate update."))

    async def scenario():
        nonlocal clock_offset
        run = "human-expiry-" + str(during_revision)
        handle = await _start(run)
        store = durable.RunClient()
        assert await asyncio.to_thread(reached.wait, 10)
        first = await _event(journal, run, "plan")
        await asyncio.to_thread(
            store.approve, run, "alice", first["version"], "revise" if during_revision else "approve",
            key="before-expiry", feedback="Add scope." if during_revision else None,
        )
        if not during_revision:
            clock_offset = 60
        release.set()
        assert await asyncio.wait_for(handle.get_result(), 10) == {"approval": "expired"}
        assert len(models) == (2 if during_revision else 1)
        assert await _event(journal, run, "plan") == first
        assert await journal.get_event_async(run, "brief_locked", 0) is None

    install_inference(monkeypatch, infer)
    asyncio.run(scenario())


def test_native_manual_edits_create_new_versions_and_only_one_approval_enters_manager(
    journal, domain_facts, monkeypatch,
):
    _, models, _, _ = domain_facts
    entering = []

    async def start_manager(run_id, state, config):
        entering.append(state.brief)
        raise RuntimeError("Reached the Manager gate")

    monkeypatch.setattr(manager, "run_manager", start_manager)
    install_inference(monkeypatch, lambda _: json.dumps(dict(action="ready", questions=[], brief_md=BRIEF)))

    async def scenario():
        run = "human-approval-gate"
        handle = await _start(run)
        store = durable.RunClient()

        async def plan_at(revision):
            return await _waiting_interaction(
                journal, run, "plan", "awaiting_approval", lambda value: value["revision"] == revision,
            )

        first = await plan_at(1)
        await asyncio.to_thread(
            store.approve, run, "alice", first["version"], "edit", BRIEF + "\nManual scope.", key="edit-b",
        )
        second = await plan_at(2)
        await asyncio.to_thread(
            store.approve, run, "alice", second["version"], "edit", BRIEF, key="edit-a",
        )
        third = await plan_at(3)
        assert first["content_hash"] == third["content_hash"] != second["content_hash"]
        assert len({plan["version"] for plan in (first, second, third)}) == 3
        assert third["ai_revision"]["used"] == 0 and third["expires_at"] == first["expires_at"]
        assert not entering and len(models) == 1

        # Simulate two approvals that already passed admission before consumption.
        command = dict(owner="alice", version=third["version"], decision="approve")
        await asyncio.gather(*(
            journal.send_async(
                run, command, topic="approval",
                idempotency_key=f"human:{run_data.digest(dict(run_id=run, owner='alice', key=key))}",
            )
            for key in ("approve-one", "approve-two")
        ))
        with pytest.raises(RuntimeError, match="Reached the Manager gate"):
            await asyncio.wait_for(handle.get_result(), 10)
        assert len(entering) == 1
        assert entering[0].markdown == BRIEF and entering[0].version == third["version"]
        assert await _event(journal, run, "brief_locked") == third["version"]
        states = _mailbox(store, run)
        assert sorted(states[_human_message_id(run, key)] for key in ("approve-one", "approve-two")) == [False, True]
        with pytest.raises(RunConflict, match="no longer waiting"):
            await asyncio.to_thread(
                store.approve, run, "alice", third["version"], "edit", BRIEF, key="locked-edit",
            )

    asyncio.run(scenario())


def test_approved_manager_rebuilds_committed_tool_results(journal, domain_facts, monkeypatch):
    _, models, tools, publications = domain_facts
    contexts = {}

    async def scenario():
        parallel_started = asyncio.Event()
        plan_calls = report_calls = 0
        approved_candidate = None

        @business_tool(domain="web_search")
        async def web_search(context: ToolContext, query: str) -> str:
            contexts[query] = context.context
            if query in {"left", "right"}:
                if {"left", "right", "company"} <= contexts.keys():
                    parallel_started.set()
                await asyncio.wait_for(parallel_started.wait(), timeout=4)
            return f"Public evidence for {query} [https://example.test/news]"

        @business_tool(domain="rag")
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
                assert {tool.name for tool in call["tools"]} == {"get_research_result", "get_tool_result"}
                assert all(text in rendered for text in ("Edited Brief", "timeline report", "company report", "Reach is unverified.", "risk assessment", "response strategy"))
                report_calls += 1
                if report_calls == 2:
                    revision_input = data[0]["content"]
                    assert REPORT in revision_input and "Add owners and timing" in revision_input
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
                assert {tool.name for tool in call["tools"]} == {"public_signal", "internal_knowledge", "report_agent", "get_research_result", "get_tool_result"}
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
            assignment = data[0]["content"]
            task = assignment.split("Manager's current evidence assignment:\n", 1)[1].splitlines()[0]
            if task == "timeline":
                assert assignment.count("RESEARCH_") == 2
                assert all(report not in assignment for report in ("left report", "right report", "company report"))
            if outputs:
                return _evidence(task)
            name = "rag_search" if task == "company" else "web_search"
            assert {tool.name for tool in call["tools"]} == {name, "get_research_result", "get_tool_result"}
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
        left_source = left.harness.results["shared-inner-id"]
        right_source = right.harness.results["shared-inner-id"]
        assert left_source.result_ref != right_source.result_ref
        assert "Public evidence for left" in left_source.model_output
        assert "Public evidence for right" in right_source.model_output
        assert left_source.status == right_source.status == "succeeded"
        snapshot = durable.RunClient().get(run, "alice")
        assert snapshot["usage"]["model_calls"] == len(models)
        assert snapshot["usage"]["tool_calls"] == len(tools) == 4

        steps = await journal.list_workflow_steps_async(run)
        names = [step["function_name"] for step in steps]
        assert names.count("por.manager_tool") == 9
        assert names.count("_model_call_step") == 7
        stored = [
            step["output"]["artifact"]
            for step in steps
            if step["function_name"] == "por.manager_tool"
            and step["output"]["tool_call_id"] == "revision"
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
            if wf.name not in {"por.run", "por.events", "por.lifecycle"}
        ]

    asyncio.run(scenario())


def test_manager_can_deliver_with_shared_call_limit(journal, domain_facts, monkeypatch):
    request, models, tools, _ = domain_facts
    request["data"]["config"]["configurable"].update(
        max_model_calls=8, enabled_business_agents=["public_signal"],
    )

    @business_tool(domain="web_search")
    async def web_search(context: ToolContext, query: str) -> str:
        return f"Official evidence for {query}"

    async def catalog(_config):
        return [web_search]

    async def infer(ref, call):
        prompt = call.get("system_instructions") or ""
        if ref == "openai:report":
            assert len(models) == 6
            assert "get_research_result" in {tool.name for tool in call["tools"]}
            return REPORT
        if "You prepare enterprise public-opinion research" in str(call["input"]):
            return json.dumps({"action": "ready", "questions": [], "brief_md": BRIEF})
        outputs = _outputs(call["input"])
        if not prompt.startswith(manager.MANAGER_PROMPT):
            return _evidence("recall") if outputs else [_call("web_search", "search", {"query": "recall"})]
        if not outputs:
            return [_call("public_signal", "public", {"task": "Verify the recall"})]
        if "draft" not in outputs:
            assert "Model calls outside the delivery reserve" not in prompt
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

    @business_tool(domain="web_search")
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
            if case == "stale" and "revise with the prior evidence" in str(input_items):
                assert "first report" in str(input_items) and "new evidence report" not in str(input_items)
            return "# One heading\nInsufficient." if case == "invalid-markdown" else REPORT
        outputs = _outputs(input_items)
        if not prompt.startswith(manager.MANAGER_PROMPT):
            task = input_items[0]["content"].split("Manager's current evidence assignment:\n", 1)[1].splitlines()[0]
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


def _specialist(search, *, script=None, coordination=False):
    config = Configuration(budget_enabled=False)
    parent = SDKContextHarness(role="manager", task_id="manager")

    async def infer(call):
        assert [item.name for item in call["tools"]] == [search.name]
        return [_call(search.name, "inner")]

    declaration = specialist_tool(
        Agent(
            name="public_signal",
            model=_ControlledModel(script or infer),
            output_type=ResearchResult if script is not None else None,
            tools=tools_manager.ToolManager.bind([search]),
        ),
        role="public_signal",
        description="Collect public evidence",
        domains=frozenset({"web_search"}),
        declarations=[search],
        config=config,
        runtime_config={},
        parameters=manager.ResearchAssignment,
        assignment=lambda _params: ("Approved assignment", None, None),
    )
    parent.tool_executor = tool_executor.ToolExecutor(
        "manager",
        frozenset({"core"}),
        {},
        {declaration.name: declaration},
        coordination=coordination or DBOS.workflow_id is not None,
    )
    return parent, declaration


def test_cancelled_specialist_joins_its_tool_and_restores_parent_context(budget_db):
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        child = None

        @business_tool(domain="web_search", drain_on_cancel=True)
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
        scope = StageContext("run", "manager", "manager_research", 0, Configuration())
        token = stage_context.set(scope)
        try:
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
                assert child.results["inner"].status == "running"
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=2)
            assert context.context is original and not parent.results
            assert child.results["inner"].status == "succeeded"
            assert [row["status"] for row in budget_db.receipts("tool_calls")] == ["returned"]
        finally:
            stage_context.reset(token)

    asyncio.run(scenario())


def test_parallel_specialist_calls_keep_independent_contexts(monkeypatch, budget_db):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        children = {}

        @business_tool(domain="web_search")
        async def search(context: ToolContext):
            child = context.context.harness
            children[child.task_id] = (child, stage_context.get())
            if len(children) == 2:
                entered.set()
            await release.wait()
            return child.task_id

        async def infer(call):
            if outputs := _outputs(call["input"]):
                return _evidence(outputs["same-inner"])
            return [_call(search.name, "same-inner")]

        async def step(_options, execute):
            return await execute()

        monkeypatch.setattr(tool_executor.DBOS, "run_step_async", step)
        parent, declaration = _specialist(search, script=infer, coordination=True)
        original = parent.context
        (bound,) = tools_manager.ToolManager.bind([declaration])
        contexts = [
            ToolContext(
                context=original, tool_name=declaration.name, tool_call_id=call_id,
                tool_arguments='{"task":"assignment"}',
            )
            for call_id in ("left", "right")
        ]
        scope = StageContext("run", "manager", "manager_research", 0, Configuration())
        token = stage_context.set(scope)
        try:
            async with parent.invocation():
                tasks = [
                    asyncio.create_task(bound.on_invoke_tool(ctx, ctx.tool_arguments))
                    for ctx in contexts
                ]
                try:
                    await asyncio.wait_for(entered.wait(), timeout=2)
                finally:
                    release.set()
                    await asyncio.gather(*tasks)
            left, left_scope = children["left"]
            right, right_scope = children["right"]
            assert left is not right and left.tool_executor is not right.tool_executor
            assert left_scope.stage_id != right_scope.stage_id
            assert left_scope.owner_task is not right_scope.owner_task
            assert stage_context.get() is scope
            assert all(ctx.context is original for ctx in contexts)
            assert left.results["same-inner"].model_output == "left"
            assert right.results["same-inner"].model_output == "right"
            assert parent.results["left"].artifact["result"]["findings"] == ["Verified: left"]
            assert parent.results["right"].artifact["result"]["findings"] == ["Verified: right"]
            assert budget_db.usage()["tool_calls"] == 2
        finally:
            stage_context.reset(token)

    asyncio.run(scenario())


def test_tool_control_error_survives_sdk_and_sqlite(journal):
    @business_tool(domain="web_search")
    async def search(context: ToolContext):
        raise ExecutionControlError("Native executor lost ownership")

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
        with pytest.raises(ExecutionControlError):
            await persisted.get_result()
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
        assert isinstance(error, ExecutionControlError)

    asyncio.run(scenario())


def test_manager_step_restarts_uncommitted_specialist_and_replays_committed_result(
    monkeypatch,
):
    from types import SimpleNamespace

    bodies, models, admissions, outcomes, children = [], [], [], [], []
    memory = {}
    checkpoint = None
    commit = False
    serializer = RunJSON()

    async def run_step(options, invoke):
        nonlocal checkpoint
        assert options == {"name": "por.manager_tool", "preemptible": True}
        if checkpoint is not None:
            return serializer.deserialize(checkpoint)
        result = await invoke()
        artifact = result["artifact"]
        assert memory["run", "public_signal", artifact["id"]] == artifact
        assert "args" not in result and "observation" not in result
        if not commit:
            raise ExecutionControlError("Journal commit lost")
        checkpoint = serializer.serialize(result)
        return result

    def admit(scope, *_args, **_kwargs):
        call_id = uuid4().hex
        admissions.append((call_id, scope.generation))
        return call_id

    def finish(_run, call_id, status):
        outcomes.append((call_id, status))
        return True

    async def observe(*_args, **_kwargs):
        pass

    def save(run, role, ref, value):
        if ref.startswith("RESEARCH_"):
            assert children[-1].results["same-inner"].status == "succeeded"
            assert len(admissions) == len(outcomes)
        memory.setdefault((run, role, ref), value)

    monkeypatch.setattr(tool_executor, "DBOS", SimpleNamespace(
        workflow_id="run", step_id=7, executor_id="worker", run_step_async=run_step,
    ))
    monkeypatch.setattr(sdk_context, "DBOS", tool_executor.DBOS)
    monkeypatch.setattr(agent_memory, "_save", save)
    monkeypatch.setattr(budget.BudgetManager, "admit_tool", admit)
    monkeypatch.setattr(budget.BudgetManager, "admit_agent", lambda *_: None)
    monkeypatch.setattr(budget.BudgetManager, "settle_tool", finish)
    monkeypatch.setattr(execution, "read_request", lambda *_: {"cancel_requested": False})
    monkeypatch.setattr(StageContext, "observe", observe)

    @business_tool(domain="web_search")
    async def search(context: ToolContext):
        bodies.append(context.tool_call_id)
        children.append(context.context.harness)
        return "Cited evidence"

    async def infer(call):
        outputs = _outputs(call["input"])
        models.append(bool(outputs))
        if outputs:
            original = json.loads(outputs["same-inner"])
            assert original["output"] == "Cited evidence"
            return _evidence("repeated")
        assert len(call["input"]) == 1 and call["input"][0]["content"] == "Approved assignment"
        return [_call(search.name, "same-inner")]

    async def dispatch():
        parent, declaration = _specialist(search, script=infer, coordination=True)
        original = parent.context
        context = ToolContext(
            context=original,
            tool_name=declaration.name,
            tool_call_id="outer",
            tool_arguments='{"task":"assignment"}',
        )
        token = stage_context.set(
            StageContext("run", "manager", "manager_research", 0, Configuration())
        )
        try:
            sdk_tool = tools_manager.ToolManager.bind([declaration])[0]
            result = await sdk_tool.on_invoke_tool(context, context.tool_arguments)
            state = RunState(ApprovedBrief(BRIEF, "brief-version"))
            research = manager._ManagerResearch(state, {})
            monkeypatch.setattr(manager, "publish_manager_result", lambda _: None)
            await research._accept(parent)
            artifact = state.research_results["outer"]
            assert parent.accepted_artifacts[artifact.id] == ("public_signal", tuple(artifact.tool_refs))
        finally:
            assert context.context is original
            stage_context.reset(token)
        return result, parent.results["outer"], len(admissions)

    async def scenario():
        nonlocal commit
        with pytest.raises(ExecutionControlError, match="Journal commit lost"):
            await dispatch()
        assert checkpoint is None and len(admissions) == 1
        lost = {ref for _, _, ref in memory}
        assert len(lost) == 2
        commit = True
        second, second_record, second_budget = await dispatch()
        replay, replay_record, replay_budget = await dispatch()
        assert second == replay
        assert second_record.artifact == replay_record.artifact
        artifact = replay_record.artifact
        [tool_ref] = artifact["tool_refs"]
        assert {artifact["id"], tool_ref}.isdisjoint(lost)
        assert len(memory) == 4
        assert memory["run", "public_signal", artifact["id"]] == artifact
        assert replay_record.status == "succeeded"
        assert (second_budget, replay_budget) == (2, 2)

    asyncio.run(scenario())
    assert models == [False, True, False, True]
    assert bodies == ["same-inner", "same-inner"]
    assert len({child.sdk_run_id for child in children}) == 2
    assert len(admissions) == 2 and admissions[0][0] != admissions[1][0]
    assert outcomes == [(call_id, "returned") for call_id, _ in admissions]


def test_lifecycle_allows_active_specialists_to_finish_calls_before_cancelled_sse(
    journal, domain_facts, monkeypatch
):
    request, models, tools, _ = domain_facts
    request["data"]["config"]["configurable"]["enabled_business_agents"] = [
        "public_signal"
    ]

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        completed = []
        entered = []

        @business_tool(domain="web_search")
        async def web_search(context: ToolContext):
            entered.append(context.context.harness.task_id)
            if len(entered) == 2:
                started.set()
            await release.wait()
            completed.append(context.context.harness.task_id)
            return "Evidence received before cooperative exit"

        async def catalog(_config):
            return [web_search]

        async def infer(ref, call):
            prompt = call.get("system_instructions") or ""
            if "You prepare enterprise public-opinion research" in str(call["input"]):
                return json.dumps(
                    {"action": "ready", "questions": [], "brief_md": BRIEF}
                )
            if prompt.startswith(manager.MANAGER_PROMPT):
                return [
                    _call("public_signal", name, {"task": name}) for name in ("left", "right")
                ]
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
            request["cancel_requested"] = True
            for _ in range(2):
                await journal.send_async(
                    run + ":lifecycle", "cancel", topic="lifecycle", idempotency_key="same-cancel"
                )
            async with asyncio.timeout(5):
                while not any(
                    step["function_name"] == "por.completion_facts"
                    for step in await journal.list_workflow_steps_async(run + ":lifecycle")
                ):
                    await asyncio.sleep(0.05)
            assert (await handle.get_status()).status == "PENDING"
            live = await journal.get_event_async(run + ":events", "delivery", 0)
            assert live and not live.get("terminal")
            assert not completed
        finally:
            release.set()
        assert await handle.get_result() == {"cancelled": True}
        await _delivered(journal, run)
        frames = durable.RunClient().read_events(run, "alice", 0)
        assert frames[-1]["type"] == "done" and frames[-1]["status"] == "cancelled"
        assert sum(event["type"] == "done" for event in frames) == 1
        assert sorted(completed) == sorted(entered) == ["left", "right"]
        assert len(models) == 4 and len(tools) == 2
        assert all(receipt is not None for receipt in models.values())
        assert not any(event["type"] == "report" for event in frames)

    asyncio.run(scenario())


def test_accept_rejects_stale_report_from_parallel_evidence_batch(monkeypatch):
    state = RunState(ApprovedBrief(BRIEF, "brief-version"))
    research = manager._ManagerResearch(state, {})
    harness = SDKContextHarness(role="manager", task_id="test")
    publications = []
    monkeypatch.setattr(manager, "publish_manager_result", publications.extend)

    def record(call_id, role, turn, artifact):
        return ObservedToolResult(
            call_id, role, "{}", turn, status="succeeded", artifact=artifact,
        )

    def research_record(call_id, turn):
        return record(call_id, "public_signal", turn, {
            "id": "RESEARCH_" + call_id, "role": "public_signal", "task": call_id,
            "evidence_collected": True, "result": json.loads(_evidence(call_id)),
        })

    async def scenario():
        token = stage_context.set(
            StageContext("run", "manager", "manager_research", 0, research.options)
        )
        try:
            harness.results["first"] = research_record("first", 1)
            await research._accept(harness)
            review = manager.ReportAssignment.model_validate_json(_review_call("review").arguments).review
            reviewed = {"research_version": state.research_version, "conclusion": review.model_dump()}
            candidate = {"id": "FIRST", "markdown": REPORT, "review": reviewed}
            harness.results["draft"] = record("draft", "report_agent", 2, candidate)
            harness.results["parallel"] = record("parallel", "report_agent", 2, dict(candidate, id="EXTRA"))
            await research._accept(harness)
            assert state.report and state.report.id == "FIRST"
            assert "EXTRA" not in harness.accepted_artifacts
            assert harness.protected_tool_call_id == "draft"
            state.report_approval = ManagerResult(approved=True, report_id="FIRST", reason="Reviewed")
            harness.results["a-stale"] = record("a-stale", "report_agent", 3, dict(candidate, id="STALE"))
            harness.results["z-new"] = research_record("z-new", 3)
            await research._accept(harness)
            await research._accept(harness)
            assert state.report is state.review is state.report_approval is None
            assert "STALE" not in harness.accepted_artifacts
            assert harness.protected_tool_call_id is None
            assert list(state.research_results) == ["first", "z-new"]
            assert reviewed["research_version"] != state.research_version
            assert len(publications) == 4
        finally:
            stage_context.reset(token)

    asyncio.run(scenario())


def test_root_retry_reexecutes_failed_specialist_and_bills_each_actor_call(
    journal,
    domain_facts,
    monkeypatch,
):
    request, model_bills, tool_bills, _ = domain_facts
    request["data"]["config"]["configurable"]["enabled_business_agents"] = [
        "public_signal"
    ]
    generation = 0
    launches = []
    child_entries = 0

    monkeypatch.setattr(dbos_workflow, "run_generation", lambda run: generation)
    monkeypatch.setattr(run_data, "retry_generation", lambda db, run: generation)
    monkeypatch.setattr(durable, "retry_generation", lambda db, run: generation)

    @business_tool(domain="web_search", name_override="web_search")
    async def actor(context: ToolContext):
        launches.append(context.tool_call_id)
        return "Cited evidence"

    async def catalog(_config):
        return [actor]

    monkeypatch.setattr(tools_manager, "get_all_tools", catalog)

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
                    _call("public_signal", "outer", {"task": "check the actor"})
                ]
            by_call = {item["call_id"]: item["output"] for item in outputs}
            if "draft" not in by_call:
                return [_review_call("draft")]
            if "read-draft" not in by_call:
                return [_read_report(by_call["draft"], "read-draft")]
            return _decision(json.loads(by_call["draft"])["result_id"])
        if not outputs:
            child_entries += 1
            return [_call("web_search", "same-child-call")]
        if child_entries == 1:
            raise RuntimeError(
                "Controlled failure after the first Actor returned"
            )
        return _evidence("actor")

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
        assert launches == ["same-child-call"]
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
        with SetWorkflowID(run + ":lifecycle:1"):
            await DBOS.start_workflow_async(
                dbos_workflow.lifecycle_workflow, run, 1, target
            )
        delivery = await _delivered(journal, run, generation=1)
        assert delivery["offset"] > failed["offset"]
        assert launches == ["same-child-call", "same-child-call"] and child_entries == 2
        assert len(tool_bills) == 2
        assert len(model_bills) > model_count
        rows = durable.RunClient().read_events(run, "alice", failed["offset"], 300)
        assert rows[-1]["type"] == "done" and rows[-1]["status"] == "completed"
        assert any(row["type"] == "retry_started" for row in rows)
        assert sum(row["type"] == "agent_report" for row in rows) == 1

    asyncio.run(scenario())
