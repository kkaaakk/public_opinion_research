"""Tool originals and accepted artifacts through the memory tools, using a DB substitute."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.configuration import Configuration
from open_deep_research.ids import stable_id
from open_deep_research.runtime import agent_memory
from open_deep_research.runtime.agent_memory import (
    load_memory,
    save_memory,
    tool_result_reference,
)
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.state import ReportArtifact, ResearchArtifact, ResearchResult
from open_deep_research.tools import business_tool
from open_deep_research.tools.memory import (
    RESULT_PAGE_CHARS,
    get_research_result,
    get_tool_result,
)
from open_deep_research.workflow.execution import ExecutionControlError
from open_deep_research.workflow.manager import _read_candidate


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


def _harness(role, *tools, run_id="run", attempt="attempt"):
    harness = SDKContextHarness(
        role=role, task_id="assignment", attempt_id=attempt,
        config=Configuration(memory={"tool_result_max_chars": 120, "tool_result_preview_chars": 30}),
    )
    harness.run_id = run_id
    declarations = [*tools, get_research_result, get_tool_result]
    harness.tool_executor = ToolExecutor(
        role, frozenset(tool.domain for tool in declarations), {},
        {tool.name: tool for tool in declarations},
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
def test_tool_executor_saves_business_or_large_results_once(memory_db, domain, size):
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
        assert harness.results["lookup"].evidence == (domain == "web_search")
        if domain == "core" and size == 10:
            assert output == original and not memory_db.writes
            return
        visible = json.loads(output)
        ref = visible["result_ref"]
        assert harness.results["lookup"].model_output == output
        if size == 500:
            assert visible["offloaded"] and visible["preview"] == original[:30]
            assert visible["source_urls"] == ["https://example.test/source"]
            assert len(output) < len(original)
        else:
            assert visible["output"] == original
        first = json.loads(await _invoke(harness, "get_tool_result", "page1", result_ref=ref, limit=60))
        rest = json.loads(await _invoke(harness, "get_tool_result", "page2", result_ref=ref, offset=first["next_offset"]))
        assert first["content"] + rest["content"] == original
        assert first["total_chars"] == len(original) and rest["next_offset"] is None
        assert first["call_id"] == "lookup" and first["tool_name"] == lookup.name
        assert memory_db.writes == [("run", "public_signal", ref)]

    asyncio.run(scenario())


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

        accepted = {stable_id("RESEARCH", kept): ("internal_knowledge", (kept,))}
        readers = (
            (_harness("public_signal"), False),
            (_harness("report_agent", run_id="another-run"), False),
            (_harness("internal_knowledge", attempt="follow-up"), True),
            (_harness("manager"), True),
            (_harness("report_agent"), True),
        )
        for reader, permitted in readers:
            reader.accepted_artifacts = accepted.copy()
            denied = await _invoke(reader, "get_tool_result", "orphan", result_ref=lost)
            assert "unavailable" in denied
            output = await _invoke(reader, "get_tool_result", "accepted", result_ref=kept)
            if permitted:
                assert "[SOURCE: policy.md]" in json.loads(output)["content"]
            else:
                assert "unavailable" in output
        assert len(memory_db.writes) == 2

    asyncio.run(scenario())


def test_accepted_research_is_paged_from_business_storage(memory_db):
    result = ResearchArtifact(
        id=stable_id("RESEARCH", "public notice"),
        role="public_signal",
        task="Verify when shipments began",
        result=ResearchResult(
            report="Long notice [https://example.test/notice]\n" * 500,
            findings=["Shipment dates differ"], evidence_gaps=["Confirm the regional date"],
        ),
        evidence_collected=True,
    )

    async def scenario():
        await save_memory("run", result.role, result.id, result.model_dump(mode="json"))
        reader = _harness("internal_knowledge")
        rejected = await _invoke(reader, "get_research_result", "unaccepted", result_id=result.id)
        assert "unavailable" in rejected
        reader.accepted_artifacts[result.id] = (result.role, ())
        for section in ("full", "markdown"):
            offset, pages = 0, []
            while offset is not None:
                output = await _invoke(
                    reader, "get_research_result", f"{section}-{offset}",
                    result_id=result.id, section=section, offset=offset,
                )
                page = json.loads(output)
                assert page["offset"] == offset and len(page["content"]) <= RESULT_PAGE_CHARS
                pages.append(page["content"])
                offset = page["next_offset"]
            assert len(pages) > 1 and len("".join(pages)) == page["total_chars"]
            if section == "full":
                assert json.loads("".join(pages)) == result.model_dump(mode="json")
            else:
                assert "".join(pages) == result.result.report
        beyond = await _invoke(
            reader, "get_research_result", "beyond",
            result_id=result.id, section="markdown", offset=len(result.result.report) + 1,
        )
        assert "Offset exceeds" in beyond and len(memory_db.writes) == 1

    asyncio.run(scenario())


def test_manager_review_requires_every_page_of_the_current_candidate(memory_db):
    report = ReportArtifact.model_validate({
        "id": stable_id("REPORT", "candidate"),
        "markdown": "# Evidence\n" + "Sources agree. " * 900 + "\n## Response\nVerify timing.",
        "review": {
            "research_version": "evidence-version",
            "conclusion": {
                "research_complete": True, "confirmed_findings": [], "unresolved_claims": [],
                "conflicts": [], "research_gaps": [],
            },
        },
    })

    async def scenario():
        await save_memory("run", "report_agent", report.id, report.model_dump(mode="json"))
        manager = _harness("manager")
        manager.accepted_artifacts[report.id] = ("report_agent", ())
        await _invoke(manager, "get_research_result", "full", result_id=report.id)
        await _invoke(manager, "get_research_result", "last", result_id=report.id, section="markdown", offset=RESULT_PAGE_CHARS)
        assert not _read_candidate(manager, report)
        await _invoke(manager, "get_research_result", "first", result_id=report.id, section="markdown")
        assert _read_candidate(manager, report)
        assert not _read_candidate(manager, report.model_copy(update={"id": stable_id("REPORT", "revision")}))
        assert len(memory_db.writes) == 1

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
