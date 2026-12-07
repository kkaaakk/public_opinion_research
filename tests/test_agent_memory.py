"""Tool originals and accepted artifacts through the memory tools, using a DB substitute."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from agents import Agent
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.configuration import Configuration
from open_deep_research.ids import stable_id
from open_deep_research.runtime import agent_memory
from open_deep_research.runtime import tool_executor as runtime_tools
from open_deep_research.runtime.agent_memory import (
    load_memory,
    research_result_reference,
    save_memory,
    tool_result_reference,
)
from open_deep_research.runtime.sdk_context import ObservedToolResult, SDKContextHarness
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.state import ResearchResult
from open_deep_research.tools import business_tool
from open_deep_research.tools.manager import ToolManager
from open_deep_research.tools.memory import (
    RESULT_PAGE_CHARS,
    get_research_result,
    get_tool_result,
)
from open_deep_research.web.run_data import RunJSON
from open_deep_research.workflow.execution import ExecutionControlError


@pytest.fixture
def memory_db(monkeypatch):
    rows = {}
    writes = []

    def key(params):
        return params["run"], params["role"], params["ref"]

    def insert(statement, params):
        assert "ON CONFLICT (run_id, role, ref) DO NOTHING" in str(statement)
        identity = key(params)
        writes.append(identity)
        if identity in rows:
            return SimpleNamespace(rowcount=0)
        rows[identity] = params["value"]
        return SimpleNamespace(rowcount=1)

    def scalar(statement, params):
        assert "run_id=:run AND role=:role AND ref=:ref" in str(statement)
        value = rows.get(key(params))
        return json.loads(value) if value is not None else None

    db = SimpleNamespace(execute=insert, scalar=scalar)
    engine = SimpleNamespace(begin=lambda: nullcontext(db), connect=lambda: nullcontext(db))
    monkeypatch.setattr(agent_memory, "domain_engine", lambda: engine)
    return SimpleNamespace(rows=rows, writes=writes)


def _harness(role, *tools, run_id="run", attempt="attempt", coordination=False):
    harness = SDKContextHarness(
        role=role, task_id="assignment", attempt_id=attempt,
        config=Configuration(memory={"tool_result_max_chars": 120}),
    )
    harness.run_id = run_id
    declarations = [*tools, get_research_result, get_tool_result]
    harness.tool_executor = ToolExecutor(
        role, frozenset(tool.domain for tool in declarations), {},
        {tool.name: tool for tool in declarations},
        coordination=coordination,
    )
    return harness


async def _invoke(harness, name, call_id, **params):
    tool = harness.tool_executor.tools[name].sdk_tool
    arguments = json.dumps(params)
    context = ToolContext(
        context=harness.context, tool_name=name, tool_call_id=call_id,
        tool_arguments=arguments,
    )
    return await harness.tool_executor.invoke(tool, context, arguments)


def test_agent_memory_writes_are_immutable_and_scoped(memory_db):
    async def scenario():
        original = {"invocation_id": "attempt", "tool_name": "web_search", "call_id": "call", "output": "original"}
        ref = tool_result_reference("run", "public_signal", original)
        await save_memory("run", "public_signal", ref, original)
        await save_memory("run", "public_signal", ref, original)
        with pytest.raises(ExecutionControlError, match="Conflicting"):
            await save_memory("run", "public_signal", ref, {**original, "output": "different"})
        stored = await load_memory("run", "public_signal", ref)
        assert stored == original
        stored["output"] = "local edit"
        assert await load_memory("run", "public_signal", ref) == original
        assert await load_memory("run", "internal_knowledge", ref) is None
        assert await load_memory("another-run", "public_signal", ref) is None
        assert await load_memory("run", "public_signal", "TOOL_invalid") is None
        assert len(memory_db.rows) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("domain,size", [
    ("web_search", 10), ("web_search", 500), ("core", 10), ("core", 500),
])
def test_tool_executor_saves_original_once_and_returns_a_page(memory_db, domain, size):
    original = "evidence " * size + "https://example.test/source"

    @business_tool(domain=domain)
    async def lookup(_context: ToolContext, fail: bool = False):
        if fail:
            raise ValueError("provider unavailable")
        return original

    async def scenario():
        harness = _harness("public_signal", lookup)
        output = await _invoke(harness, lookup.name, "lookup")
        assert output == await _invoke(harness, lookup.name, "lookup")
        failure = await _invoke(harness, lookup.name, "failed", fail=True)
        assert failure == "Error executing tool: provider unavailable"
        assert harness.results["failed"].result_ref is None
        record = harness.results["lookup"]
        visible = json.loads(output)
        ref = visible["result_ref"]
        assert record.result_ref == ref
        assert visible["content"] == original[:120]
        assert visible["tool_name"] == lookup.name and visible["offset"] == 0
        assert visible["next_offset"] == (120 if len(original) > 120 else None)
        assert visible["read_with"] == "get_tool_result"
        first = json.loads(await _invoke(harness, "get_tool_result", "page1", result_ref=ref, limit=60))
        rest = json.loads(await _invoke(harness, "get_tool_result", "page2", result_ref=ref, offset=first["next_offset"]))
        assert first["content"] + rest["content"] == original
        assert first["total_chars"] == len(original) and rest["next_offset"] is None
        assert first["call_id"] == "lookup" and first["tool_name"] == lookup.name
        assert memory_db.writes == [("run", "public_signal", ref)]

    asyncio.run(scenario())


def test_sdk_native_history_keeps_the_page_and_memory_keeps_the_original(memory_db):
    full = "Verifiable opening and source https://example.test/notice\n" + "原文" * 15000

    @business_tool(domain="web_search")
    async def lookup(_context: ToolContext):
        return full

    async def scenario():
        harness = _harness("public_signal", lookup)
        model = ScriptedModel([
            [function_call(lookup.name, {}, call_id="long-page")],
            [assistant_message("Evidence collected")],
        ])
        agent = Agent(name="fixture", model=model, tools=ToolManager.bind([lookup]))
        result = await harness.run(agent, "Check the notice")
        actual = next(item for item in result.to_input_list() if item.get("type") == "function_call_output")
        sent = next(item for item in model.calls[1].input if item.get("type") == "function_call_output")
        assert sent == actual
        visible = json.loads(actual["output"])
        assert visible["content"] == full[:120] and visible["next_offset"] == 120
        stored = await load_memory("run", "public_signal", visible["result_ref"])
        assert stored["output"] == full

    asyncio.run(scenario())


def test_committed_first_page_and_memory_read_replay_without_tool_invocation(memory_db, monkeypatch):
    original = "Unicode 原文 " * 100
    journal, calls = [], []
    serializer = RunJSON()
    replay = None

    @business_tool(domain="web_search")
    async def lookup(_context: ToolContext):
        calls.append("lookup")
        return original

    async def step(_options, execute):
        if replay is not None:
            return serializer.deserialize(next(replay))
        saved = await execute()
        journal.append(serializer.serialize(saved))
        return saved

    monkeypatch.setattr(runtime_tools.DBOS, "run_step_async", step)

    async def dispatch():
        harness = _harness("manager", lookup, coordination=True)
        first = await _invoke(harness, lookup.name, "original")
        ref = json.loads(first)["result_ref"]
        harness.model_turn += 1
        requested = await _invoke(harness, "get_tool_result", "read", result_ref=ref, offset=120, limit=240)
        return first, requested, ref

    first, page, ref = asyncio.run(dispatch())
    saved_first, saved_read = map(serializer.deserialize, journal)
    assert saved_first["ref"] == saved_read["ref"] == ref
    assert saved_first["output"] is None and saved_read["output"] == page
    assert json.loads(page)["content"] == original[120:360]
    assert asyncio.run(load_memory("run", "manager", ref))["output"] == original
    replay = iter(journal)

    def unexpected_read(*_args):
        pytest.fail("Committed memory reads return their saved page")

    monkeypatch.setattr("open_deep_research.tools.memory.load_memory", unexpected_read)
    assert asyncio.run(dispatch()) == (first, page, ref)
    assert calls == ["lookup"] and memory_db.writes == [("run", "manager", ref)]


def test_original_visibility_requires_own_call_or_accepted_evidence(memory_db):
    @business_tool(domain="rag")
    async def lookup(_context: ToolContext):
        return "[SOURCE: policy.md] A verified internal policy."

    async def scenario():
        first = _harness("internal_knowledge", lookup, attempt="lost")
        second = _harness("internal_knowledge", lookup, attempt="committed")
        for harness in (first, second):
            await _invoke(harness, lookup.name, "same-sdk-call")
        lost = first.results["same-sdk-call"].result_ref
        kept = second.results["same-sdk-call"].result_ref
        assert lost != kept and len(memory_db.rows) == 2

        parent = _harness("manager")
        parent.results["accepted"] = ObservedToolResult(
            "accepted", "internal_knowledge", "{}", 1, status="succeeded",
            result_ref=stable_id("RESEARCH", kept), evidence_sources={kept: "internal_knowledge"},
        )
        parent.model_turn = 2
        readers = (
            (_harness("public_signal"), False),
            (_harness("manager", run_id="another-run"), False),
            (_harness("internal_knowledge", attempt="follow-up"), True),
            (parent, True),
        )
        for reader, permitted in readers:
            if reader.role != "manager":
                reader.inherit_memory(parent)
            denied = await _invoke(reader, "get_tool_result", "orphan", result_ref=lost)
            assert "unavailable" in denied
            output = await _invoke(reader, "get_tool_result", "read-accepted", result_ref=kept)
            if permitted:
                assert "[SOURCE: policy.md]" in json.loads(output)["content"]
            else:
                assert "unavailable" in output
        assert len(memory_db.writes) == 2

    asyncio.run(scenario())


def test_accepted_research_is_paged_from_business_storage(memory_db):
    role = "public_signal"
    result = ResearchResult(
        report="Long notice [https://example.test/notice]\n" * 500,
        evidence_refs=[], evidence_gaps=["Confirm the regional date"],
    )
    value = {"result": result.model_dump(mode="json"), "evidence_sources": {}}
    ref = research_result_reference("run", role, value)

    async def scenario():
        await save_memory("run", role, ref, value)
        reader = _harness("internal_knowledge")
        rejected = await _invoke(reader, "get_research_result", "unaccepted", result_id=ref)
        assert "unavailable" in rejected
        parent = _harness("manager")
        parent.results["accepted"] = ObservedToolResult(
            "accepted", role, "{}", 1, status="succeeded", result_ref=ref,
        )
        parent.model_turn = 2
        reader.inherit_memory(parent)
        for section in ("full", "markdown"):
            offset, pages = 0, []
            while offset is not None:
                output = await _invoke(
                    reader, "get_research_result", f"{section}-{offset}",
                    result_id=ref, section=section, offset=offset,
                )
                page = json.loads(output)
                assert page["offset"] == offset and len(page["content"]) <= RESULT_PAGE_CHARS
                pages.append(page["content"])
                offset = page["next_offset"]
            assert len(pages) > 1 and len("".join(pages)) == page["total_chars"]
            if section == "full":
                assert json.loads("".join(pages)) == result.model_dump(mode="json")
            else:
                assert "".join(pages) == result.report
            assert page["evidence_gaps"] == result.evidence_gaps
        beyond = await _invoke(
            reader, "get_research_result", "beyond",
            result_id=ref, section="markdown", offset=len(result.report) + 1,
        )
        assert "Offset exceeds" in beyond and len(memory_db.writes) == 1

    asyncio.run(scenario())


def test_memory_errors_and_cancellation_reach_the_executor(monkeypatch):
    @business_tool(domain="web_search")
    async def lookup(_context: ToolContext):
        return "A verified source."

    def unavailable(*_args):
        raise SQLAlchemyError("unavailable")

    async def scenario():
        harness = _harness("public_signal", lookup)
        monkeypatch.setattr(agent_memory, "_save", unavailable)
        with pytest.raises(ExecutionControlError, match="storage unavailable"):
            await _invoke(harness, lookup.name, "unavailable")
        assert harness.results["unavailable"].status == "failed"

        async def cancelled(*_args):
            return None, asyncio.CancelledError()

        monkeypatch.setattr(agent_memory, "owned_io", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await _invoke(harness, lookup.name, "cancelled")
        assert harness.results["cancelled"].status == "cancelled"
        assert all(record.result_ref is None for record in harness.results.values())

    asyncio.run(scenario())
