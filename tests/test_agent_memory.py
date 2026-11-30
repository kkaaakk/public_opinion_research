"""Role-scoped SDK Session checkpoints in the real PostgreSQL domain."""

import asyncio
import json
import re
from collections import Counter
from types import SimpleNamespace

import pytest
from agents.run import ModelInputData
from agents.tool_context import ToolContext
from sqlalchemy import text

from open_deep_research.configuration import Configuration
from open_deep_research.runtime import business_agent
from open_deep_research.runtime.agent_memory import JournalSession, load_memory
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.state import ResearchResult
from open_deep_research.tools import business_tool
from open_deep_research.tools import manager as tools_manager
from open_deep_research.tools.memory import (
    ProgressPatch,
    get_history,
    get_tool_result,
    patch_progress,
)
from open_deep_research.web.run_data import digest
from open_deep_research.workflow import manager
from open_deep_research.workflow.dbos_config import (
    VERSION,
    domain_engine,
    native_client,
)
from open_deep_research.workflow.execution import ExecutionControlError, stage_context


@pytest.mark.integration
def test_session_only_loads_selected_commits_and_preserves_raw_batches(pg_database):
    with domain_engine().begin() as db:
        db.execute(
            text(
                "INSERT INTO por_domain.requests(id, owner, request_key, session, value) "
                "VALUES ('run-a', 'owner', 'a', 'chat', '{}'), "
                "('run-b', 'owner', 'b', 'chat', '{}')"
            )
        )

    async def scenario():
        original = {"role": "user", "content": "First assignment"}
        session = await JournalSession.load("run-a", "public_signal", [])
        assert session.session_id == "run-a:public_signal"
        await session.add_items([original])
        ref = await session.save("specialist-1")
        assert ref == await session.save("specialist-1")
        assert (
            await (await JournalSession.load("run-a", "public_signal", [])).get_items()
            == []
        )
        followup = await JournalSession.load("run-a", "public_signal", [ref])
        assert await followup.get_items() == [original]
        await followup.add_items([{"role": "assistant", "content": "Cited evidence"}])
        assert await followup.pop_item() == {
            "role": "assistant",
            "content": "Cited evidence",
        }
        assert await followup.pop_item() == original
        assert await followup.get_items() == []
        for run_id, role in (("run-a", "report_agent"), ("run-b", "public_signal")):
            with pytest.raises(ExecutionControlError, match="missing"):
                await JournalSession.load(run_id, role, [ref])
        reader = await JournalSession.load("run-a", "public_signal", [ref])
        assert await reader.get_items(limit=1) == [original]
        await reader.clear_session()
        assert await reader.get_items() == []
        assert await reader.pop_item() is None
        assert await (await JournalSession.load("run-a", "public_signal", [ref])).get_items() == [original]

    asyncio.run(scenario())


def test_progress_patch_replaces_appends_removes_and_checks_role_and_version():
    current = {
        "version": 2,
        "progress": {
            "key_findings": ["wrong date"],
            "evidence_refs": ["source-a"],
            "uncertainties": ["source pending"],
        },
    }
    patch = ProgressPatch(
        expected_version=2,
        set={"key_findings": ["verified date"]},
        append={"evidence_refs": ["source-a", "source-b"]},
        remove=["uncertainties"],
    )
    assert patch_progress("public_signal", current, patch) == {
        "key_findings": ["verified date"],
        "evidence_refs": ["source-a", "source-b"],
    }
    assert current["progress"]["key_findings"] == ["wrong date"]
    with pytest.raises(_ToolRejected, match="allowed field"):
        patch_progress("report_agent", current, patch)
    with pytest.raises(_ToolRejected, match="version is 3"):
        patch_progress("public_signal", {**current, "version": 3}, patch)


COUNTEREVIDENCE = "The March notice contradicts the claim that shipments began in May."
LARGE_OUTPUT = "Index of independently archived details. " * 430 + COUNTEREVIDENCE


def add_memory_requests():
    with domain_engine().begin() as db:
        db.execute(
            text(
                "INSERT INTO por_domain.requests(id, owner, request_key, session, value) "
                "VALUES ('level-one', 'owner', 'a', 'chat', '{}'), "
                "('outside', 'owner', 'b', 'chat', '{}')"
            )
        )


@pytest.mark.integration
def test_level_one_recovers_exact_pg_output_and_preserves_errors_and_recent_turn(
    pg_database, monkeypatch
):
    from open_deep_research.runtime import sdk_context

    add_memory_requests()
    harness = SDKContextHarness(
        role="public_signal",
        task_id="level-one",
        config=Configuration(
            context_capacity_tokens=10_000, memory={"recent_model_turns": 1}
        ),
    )
    harness.run_id = "level-one"

    async def unexpected(*_args, **_kwargs):
        pytest.fail("Level 1 must never call the summary model")

    monkeypatch.setattr(sdk_context, "summarize_history", unexpected)
    outputs = [
        LARGE_OUTPUT + " Remaining raw material. " * 360,
        "Error executing tool: use the validated region. " + "error " * 420,
        "Recent output. " * 180,
    ]
    items = [{"role": "user", "content": "Check the earlier notice"}]
    for index, output in enumerate(outputs):
        call = {
            "type": "function_call",
            "call_id": f"q-{index}",
            "name": "lookup",
            "arguments": "{}",
        }
        harness._response_starts.append(digest(call))
        items.extend(
            [
                call,
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": output,
                },
            ]
        )
    original = ModelInputData(input=items, instructions="Keep original evidence")

    async def scenario():
        prepared = await harness._compact_history(original, SimpleNamespace(tools=[]))
        reads = [
            item
            for item in prepared.input
            if item.get("type") == "function_call_output"
        ]
        assert [item["call_id"] for item in reads] == ["q-0", "q-1", "q-2"]
        assert reads[1]["output"] == outputs[1] and reads[2]["output"] == outputs[2]
        reference = json.loads(reads[0]["output"])
        assert reference["offloaded"] and reference["status"] == "succeeded"
        ref = reference["result_ref"]
        stored = await load_memory("level-one", "public_signal", [ref])
        assert stored[ref]["output"] == outputs[0]
        assert not await load_memory("outside", "public_signal", [ref])
        assert not await load_memory("level-one", "internal_knowledge", [ref])
        assert original.input[2]["output"] == outputs[0]

        # PostgreSQL already has the row, but a new attempt of the same role
        # must not read a result absent from its current or committed history.
        reader = SDKContextHarness(role="public_signal", task_id="other-attempt")
        reader.run_id = harness.run_id
        arguments = json.dumps({"result_ref": ref, "offset": 10, "limit": 100})
        from open_deep_research.runtime.sdk_runtime import RunBudget
        from open_deep_research.runtime.tool_executor import ToolExecutor

        tool = get_tool_result.sdk_tool
        reader.tool_executor = ToolExecutor(
            reader.role, frozenset({"core"}), harness.config, {}, RunBudget({}),
            {tool.name: get_tool_result, get_history.name: get_history},
        )

        async def read(call_id):
            call = ToolContext(
                context=reader.context, tool_name=tool.name, tool_call_id=call_id,
                tool_arguments=arguments,
            )
            return await reader.tool_executor.invoke(tool, call, arguments)

        denied = await read("orphan")
        assert denied.startswith("Error executing tool:") and "unavailable" in denied
        reader.raw_history = original.input
        recovered = json.loads(await read("visible"))
        assert recovered["content"] == outputs[0][10:110]

        lookup = json.dumps({
            "keyword": COUNTEREVIDENCE,
        })
        call = ToolContext(
            context=reader.context, tool_name=get_history.name,
            tool_call_id="source-search", tool_arguments=lookup,
        )
        result = json.loads(await reader.tool_executor.invoke(get_history.sdk_tool, call, lookup))
        [entry] = result["entries"]
        assert entry["tool_name"] == "lookup"
        assert entry["result_ref"] == ref
        assert COUNTEREVIDENCE in entry["preview"]
        assert outputs[0][entry["output_match_offset"]:].startswith(COUNTEREVIDENCE)

    asyncio.run(scenario())


@pytest.mark.integration
def test_research_progress_compaction_followup_report_and_native_replay(
    native_case, monkeypatch, record_property
):
    from test_manager_agent import (
        BRIEF,
        _call,
        _decision,
        _install_model,
        _outputs,
        _read_report,
        _review_call,
    )

    case = native_case
    case.cfg["configurable"].update(
        research_model="openai:fixture-research",
        final_report_model="openai:fixture-report",
        rolling_compaction_model="openai:fixture-history",
        context_capacity_tokens=22_000,
        research_model_max_tokens=1200,
        final_report_model_max_tokens=1600,
        rolling_compaction_model_max_tokens=450,
        manager_max_turns=12,
        specialist_max_turns=12,
        max_model_calls=65,
        max_tool_calls=10,
        max_search_calls=10,
        budget_enabled=True,
        rag_enabled=True,
        retrieval_mode="hybrid",
        enabled_plugins=[],
        memory={
            "session_enabled": True,
            "working_memory_enabled": True,
            "recent_model_turns": 1,
            "offload_threshold": 0.10,
            "compact_threshold": 0.17,
        },
    )
    case.state["runtime"]["budget"] = {}
    parallel, entered = asyncio.Event(), set()
    turns, tool_requests = Counter(), Counter()
    summaries, model_views = [], []
    reservation = []

    async def rendezvous(role):
        entered.add(role)
        if len(entered) == 2:
            parallel.set()
        await asyncio.wait_for(parallel.wait(), 10)

    @business_tool(domain="web_search", effect="read")
    async def web_search(context: ToolContext, region: str) -> str:
        tool_requests[region] += 1
        await rendezvous("public")
        if region != "CN-SH":
            raise _ToolRejected("Region AA is invalid. Accepted region CN-SH.")
        return LARGE_OUTPUT

    @business_tool(domain="rag", effect="read")
    async def rag_search(context: ToolContext, query: str) -> str:
        await rendezvous("internal")
        return "Internal brief records an unverified May claim."

    async def catalog(_config):
        return [web_search, rag_search]

    monkeypatch.setattr(tools_manager, "get_all_tools", catalog)
    monkeypatch.setattr(
        manager, "discover_role_tools", business_agent.discover_role_tools
    )

    def progress(call_id, version, **operations):
        return _call(
            "update_research_progress",
            call_id,
            {
                "patch": {"expected_version": version, **operations},
            },
        )

    def research_output(text):
        return ResearchResult(
            report=text, findings=[text], evidence_gaps=[]
        ).model_dump_json()

    public_id = fetched_ref = None
    report = (
        "# Recall check\n\n## Evidence\n"
        + COUNTEREVIDENCE
        + "\n\n## Response\nVerify dates before publication."
    )

    async def infer(ref, call):
        nonlocal public_id, fetched_ref
        scope = stage_context.get()
        items = call["input"]
        outputs = _outputs(items)
        view = json.dumps(items, ensure_ascii=False)
        if ref == "openai:fixture-history":
            # The scripted summarizer only retains facts that are visible in
            # the previous summary or in this newly covered slice.
            summaries.append((scope.name, view))
            new = view.split("Newly covered history:", 1)[-1]
            prior = view.rsplit("Newly covered history:", 1)[0]
            if "bad-region" in new:
                assert "AA is invalid" in new and "bad-region" not in prior
            if "working-region" in new:
                assert "CN-SH" in new and COUNTEREVIDENCE in new
            source_ids = list(dict.fromkeys(re.findall(r"TOOL_[0-9a-f]{64}", view)))
            memory = ["Keep independently sourced evidence and references."]
            if "Region AA is invalid" in view or "Rejected region AA" in view:
                memory.append(
                    "Rejected region AA. The tool requires the accepted region."
                )
            if COUNTEREVIDENCE in view:
                memory.append(
                    "Successful web_search parameters were region=CN-SH. "
                    + COUNTEREVIDENCE
                )
            memory.extend(source_ids)
            reservation.append(scope.reserve_report)
            return json.dumps({"rolling_summary": " ".join(memory)})
        if "You prepare enterprise public-opinion research" in view:
            return json.dumps({"action": "ready", "questions": [], "brief_md": BRIEF})
        key = (scope.name, scope.stage_id)
        turn = turns[key]
        turns[key] += 1
        model_views.append(
            (
                scope.name,
                turn,
                view.count("<Research Progress>"),
                view.count("<History Summary>"),
            )
        )
        assert view.count("<Research Progress>") == 1
        assert view.count("<History Summary>") <= 1

        if scope.name == "manager_research":
            if turn == 0:
                return [
                    _call(
                        "public_signal", "initial-public", {"task": "initial source"}
                    ),
                    _call(
                        "internal_knowledge",
                        "initial-internal",
                        {"task": "company source"},
                    ),
                    _call(
                        "public_signal",
                        "reject-duplicate",
                        {"task": "duplicate assignment"},
                    ),
                ]
            if turn == 1:
                assert "Combine same-turn assignments" in outputs["reject-duplicate"]
                receipt = json.loads(outputs["initial-public"])
                assert "report" not in receipt and receipt["evidence_collected"]
                public_id = receipt["result_id"]
                return [
                    _call(
                        "get_research_result",
                        "read-public",
                        {"result_id": public_id, "section": "markdown"},
                    ),
                    _call(
                        "update_research_progress",
                        "invalid-note",
                        {
                            "expected_version": 0,
                            "patch": {"append": {"result_refs": [public_id]}},
                        },
                    ),
                ]
            if turn == 2:
                assert COUNTEREVIDENCE in json.loads(outputs["read-public"])["content"]
                assert (
                    "invalid update_research_progress arguments"
                    in outputs["invalid-note"]
                )
                return [
                    _call(
                        "public_signal",
                        "followup-public",
                        {"task": "repeat validated source"},
                    ),
                    progress("manager-note", 0, append={"result_refs": [public_id]}),
                ]
            if turn == 3:
                return [_review_call("draft")]
            if turn == 4:
                assert outputs["draft"].startswith("{"), outputs["draft"]
                assert "markdown" not in json.loads(outputs["draft"])
                return [_read_report(outputs["draft"], "audit-body")]
            checked = json.loads(outputs["audit-body"])
            assert checked["content"] == report
            return _decision(checked["result_id"])

        if scope.name == "report_agent":
            assert COUNTEREVIDENCE in view
            if turn == 0:
                return [
                    progress("report-note", 0, append={"citation_checks": [public_id]})
                ]
            assert "citation_checks" in view
            return report

        if scope.name == "internal_knowledge_agent":
            assert "Region AA" not in view and COUNTEREVIDENCE not in view
            if turn == 0:
                return [_call("rag_search", "internal-search", {"query": "May claim"})]
            return research_output("Internal records contain an unverified May claim.")

        assert scope.name == "public_signal_agent"
        if "repeat validated source" not in view:
            if turn == 0:
                return [_call("web_search", "bad-region", {"region": "AA"})]
            if turn == 1:
                assert "AA is invalid" in outputs["bad-region"]
                return [_call("web_search", "working-region", {"region": "CN-SH"})]
            if turn == 2:
                assert COUNTEREVIDENCE in outputs["working-region"]
                return [_call("get_research_progress", "read-progress")]
            if turn == 3:
                assert json.loads(outputs["read-progress"])["version"] == 0
                return [
                    progress(
                        "public-note", 0, append={"evidence_refs": ["official-notice"]}
                    )
                ]
            assert "official-notice" in view
            return research_output(COUNTEREVIDENCE)

        if turn == 0:
            assert (
                "<History Summary>" in view
                and "region=CN-SH" in view
                and "Rejected region AA" in view
            )
            assert "official-notice" in view
            fetched_ref = re.search(r"TOOL_[0-9a-f]{64}", view).group(0)
            return [
                _call("web_search", "reuse-correct-region", {"region": "CN-SH"}),
                _call(
                    "get_tool_result",
                    "read-original",
                    {
                        "result_ref": fetched_ref,
                        "offset": len(LARGE_OUTPUT) - 150,
                        "limit": 150,
                    },
                ),
            ]
        if turn == 1:
            assert COUNTEREVIDENCE in json.loads(outputs["read-original"])["content"]
            return [_call("get_history", "history-query", {"keyword": "bad-region"})]
        if turn == 2:
            history = json.loads(outputs["history-query"])
            assert len(history["entries"]) >= 2
            entry = next(
                row
                for row in history["entries"]
                if row["type"] == "function_call_output"
            )
            return [
                _call(
                    "get_history",
                    "history-message",
                    {"message_ref": entry["message_ref"]},
                )
            ]
        assert "AA is invalid" in json.loads(outputs["history-message"])["content"]
        return research_output(
            COUNTEREVIDENCE + " The original dated notice was recovered."
        )

    _install_model(monkeypatch, infer)

    run = case.create(approval=True)
    pending = case.wait(run, lambda value: value.get("can_approve"))
    case.client.approve(
        run["run_id"], run["owner"], pending["plan"]["version"], "approve"
    )
    done = case.wait(run, lambda value: value["events_complete"], timeout=80)
    assert done["status"] == "completed", done.get("error")
    assert done["report"].startswith(report)
    assert tool_requests == {"AA": 1, "CN-SH": 2}
    assert (
        len(summaries) >= 2 and reservation and all(value > 0 for value in reservation)
    )
    assert fetched_ref and any(
        role == "public_signal_agent" and count == 1
        for role, _, _, count in model_views
    )

    client = native_client()
    run_id = run["run_id"]
    steps = client.list_workflow_steps(run_id)
    committed_inputs = [
        step["output"] for step in steps if step["function_name"] == "por.agent_context"
    ]
    assert committed_inputs and all(
        window["input_tokens"] > 0 for window in committed_inputs
    )
    assert sum(step["function_name"] == "por.agent_session" for step in steps) == 1

    def snapshot():
        with domain_engine().connect() as db:
            memory = db.execute(
                text(
                    "SELECT role, ref, value FROM por_domain.agent_memory WHERE run_id=:run ORDER BY role,ref"
                ),
                {"run": run_id},
            ).all()
            model_count = db.scalar(
                text(
                    "SELECT count(*) FROM por_domain.model_attempts WHERE run_id=:run AND usage IS NOT NULL"
                ),
                {"run": run_id},
            )
            calls = db.execute(
                text(
                    "SELECT name, internal, search FROM por_domain.tool_calls WHERE run_id=:run ORDER BY id"
                ),
                {"run": run_id},
            ).all()
            return memory, model_count, calls

    original = snapshot()
    assert sum(ref.startswith("SESSION_") for _, ref, _ in original[0]) == 5
    assert {role for role, ref, _ in original[0] if ref.startswith("PROGRESS_")} == {
        "manager",
        "public_signal",
        "report_agent",
    }
    assert original[1] == done["usage"]["model_calls"]
    assert any(internal for _, internal, _ in original[2])
    assert all(not search for _, internal, search in original[2] if internal)
    assert (
        sum(not internal for _, internal, _ in original[2])
        == done["usage"]["tool_calls"]
    )
    assert done["usage"]["model_calls"] <= 65

    final = client.retrieve_workflow(run_id).get_result()

    async def replay():
        handle = await client.rewind_workflow_async(
            run_id, start_step=steps[-1]["function_id"] + 1, application_version=VERSION
        )
        return await asyncio.wait_for(handle.get_result(), timeout=40)

    assert asyncio.run(replay()) == final
    assert snapshot() == original
    assert tool_requests == {"AA": 1, "CN-SH": 2}

    record_property(
        "memory_acceptance",
        json.dumps(
            {
                "model_calls": done["usage"]["model_calls"],
                "input_tokens": done["usage"]["input_tokens"],
                "output_tokens": done["usage"]["output_tokens"],
                "summary_calls": len(summaries),
                "external_tool_calls": done["usage"]["tool_calls"],
                "internal_tool_calls": sum(internal for _, internal, _ in original[2]),
                "estimated_manager_input_peak": max(
                    window["input_tokens"] for window in committed_inputs
                ),
                "session_batches": sum(
                    ref.startswith("SESSION_") for _, ref, _ in original[0]
                ),
                "rewind_new_model_calls": 0,
            }
        ),
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "when"),
    [
        ("SESSION", "before-write"),
        ("SESSION", "after-write"),
        ("PROGRESS", "before-write"),
        ("PROGRESS", "after-write"),
        ("TOOL", "before-write"),
        ("TOOL", "after-write"),
        ("SUMMARY", "before-model"),
        ("SUMMARY", "before-write"),
        ("SUMMARY", "after-write"),
    ],
)
def test_real_journal_reenters_memory_boundary_once(
    pg_database, monkeypatch, kind, when
):
    from dbos import DBOS, SetWorkflowID

    from open_deep_research.runtime import agent_memory, sdk_context
    from open_deep_research.runtime.sdk_runtime import RunBudget
    from open_deep_research.runtime.tool_executor import ToolExecutor
    from open_deep_research.tools import memory
    from open_deep_research.web.run_data import RunJSON

    add_memory_requests()
    run_id = "level-one"
    interrupted = False
    generated = 0
    original_save = agent_memory.save_memory

    async def interruptible_save(run, role, ref, value):
        nonlocal interrupted
        trigger = (
            not interrupted and ref.startswith(kind + "_") and when != "before-model"
        )
        if trigger and when == "before-write":
            interrupted = True
            raise ExecutionControlError("injected before the PostgreSQL write")
        await original_save(run, role, ref, value)
        if trigger:
            interrupted = True
            raise ExecutionControlError("injected after the PostgreSQL write")

    async def summarize(*_args, **_kwargs):
        nonlocal interrupted, generated
        if when == "before-model" and not interrupted:
            interrupted = True
            raise ExecutionControlError("injected before summary generation")
        generated += 1
        return "Earlier notice contradicts the release date.", {}

    for module in (agent_memory, sdk_context, memory):
        monkeypatch.setattr(module, "save_memory", interruptible_save)
    monkeypatch.setattr(sdk_context, "summarize_history", summarize)

    async def update_progress(harness, cfg):
        declaration = memory.update_research_progress
        harness.tool_executor = ToolExecutor(
            harness.role,
            frozenset({"core"}),
            cfg,
            {},
            RunBudget(initial={}),
            {declaration.name: declaration},
        )
        arguments = json.dumps(
            {"patch": {"expected_version": 0, "append": {"key_findings": ["cited"]}}}
        )
        result = await harness.tool_executor.invoke(
            declaration.sdk_tool,
            ToolContext(
                context=harness.context,
                tool_name=declaration.name,
                tool_arguments=arguments,
                tool_call_id="patch",
            ),
            arguments,
        )
        return json.loads(result)

    async def prepare_context(harness):
        if kind == "TOOL":
            call = {
                "type": "function_call",
                "name": "lookup",
                "arguments": "{}",
                "call_id": "lookup",
            }
            earlier = [
                call,
                {
                    "type": "function_call_output",
                    "call_id": "lookup",
                    "output": LARGE_OUTPUT,
                },
            ]
        else:
            earlier = [
                {"role": "assistant", "content": "Earlier contrary notice. " * 500}
            ]
        recent = {"role": "assistant", "content": "Recent verified context."}
        items = [{"role": "user", "content": "Investigate notice"}, *earlier, recent]
        harness._response_starts = [digest(earlier[0]), digest(recent)]
        data = ModelInputData(input=items, instructions="Retain source IDs.")
        result = await harness._compact_history(data, SimpleNamespace(tools=[]))
        return {"summary": harness.history_summary, "input": result.input}

    @DBOS.workflow(name=f"test.memory.{kind}.{when}")
    async def exercise():
        async def commit():
            cfg = Configuration(
                context_capacity_tokens=6000,
                memory={
                    "recent_model_turns": 1,
                    "offload_threshold": 0.25,
                    "compact_threshold": 0.35,
                },
            )
            harness = SDKContextHarness(
                role="public_signal", task_id="memory-step", config=cfg
            )
            harness.run_id = run_id
            if kind == "SESSION":
                session = await JournalSession.load(run_id, "public_signal", [])
                assert await session.get_items() == []
                await session.add_items(
                    [{"role": "user", "content": "exactly one task"}]
                )
                return await session.save("memory-step")
            if kind == "PROGRESS":
                return await update_progress(harness, cfg)
            return await prepare_context(harness)

        return await DBOS.run_step_async({"name": "por.test_memory_checkpoint"}, commit)

    DBOS(
        config={
            "name": "por-memory-checkpoint-test",
            "application_version": VERSION,
            "system_database_url": pg_database,
            "dbos_system_schema": "por_dbos",
            "console_log_level": "CRITICAL",
            "enable_otlp": False,
            "serializer": RunJSON(),
        }
    )
    DBOS.launch()
    client = native_client()

    def persisted():
        with domain_engine().connect() as db:
            return list(
                db.execute(
                    text(
                        "SELECT ref FROM por_domain.agent_memory WHERE run_id=:run AND ref LIKE :prefix"
                    ),
                    {"run": run_id, "prefix": kind + r"\_%"},
                ).scalars()
            )

    async def scenario():
        with SetWorkflowID(run_id):
            with pytest.raises(ExecutionControlError, match="injected"):
                await exercise()
        assert interrupted
        assert len(persisted()) == int(when == "after-write")
        steps = await client.list_workflow_steps_async(run_id)
        failure = next(
            step
            for step in steps
            if step["function_name"] == "por.test_memory_checkpoint"
        )
        assert failure["error"] is not None
        handle = await client.rewind_workflow_async(
            run_id,
            start_step=failure["function_id"],
            application_version=VERSION,
        )
        result = await asyncio.wait_for(handle.get_result(), timeout=20)
        [ref] = persisted()
        if kind == "SESSION":
            assert result == ref
            loaded = await JournalSession.load(run_id, "public_signal", [ref])
            assert await loaded.get_items() == [
                {"role": "user", "content": "exactly one task"}
            ]
        elif kind == "PROGRESS":
            assert result["version"] == 1 and result["progress"] == {
                "key_findings": ["cited"]
            }
        elif kind == "SUMMARY":
            assert result["summary"]["version"] == 1
            assert result["summary"]["covered_history_until"] == 2
            assert generated == (2 if when == "before-write" else 1)
        else:
            assert result["summary"] is None
            assert ref in result["input"][2]["output"]

    try:
        asyncio.run(scenario())
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=2)
