"""The report uses committed research, bounded evidence and metered text generation."""

import asyncio

import pytest
from budget_support import observe_model_usage
from sdk_model_support import Reply, install_sequence

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import estimate_text_tokens
from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.runtime.agent_memory import (
    research_result_reference,
    tool_result_reference,
)
from open_deep_research.state import ApprovedBrief, ManagerResult
from open_deep_research.workflow import reporting
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    RunCancellationRequested,
)
from open_deep_research.workflow.reporting import (
    generate_report,
    mark_unverified_citations,
    report_input,
)

BRIEF = ApprovedBrief("# Approved scope\nResearch the recall date.", "brief")
ROLE = "public_signal"
URL = "https://example.test/notice"
RAW = {"invocation_id": "specialist", "tool_name": "web_search", "call_id": "lookup", "output": "Original URL: " + URL}
TOOL_REF = tool_result_reference("run", ROLE, RAW)
ARTIFACT = {
    "invocation_id": "manager",
    "call_id": "assignment",
    "result": {
        "report": f"The recall date is 29 November. {URL}",
        "evidence_refs": [TOOL_REF],
        "evidence_gaps": ["Reach is unknown."],
    },
    "evidence_sources": {TOOL_REF: ROLE},
}
REF = research_result_reference("run", ROLE, ARTIFACT)
RESEARCH = ManagerResult(conclusion="The recall date is 29 November. Reach is unknown.", research_refs=[REF])
REPORT_CONFIG = {"configurable": {"final_report_model": "openai:fixture"}}
VALID_REPORT = f"Date verified by {URL}. Reach is unknown."


@pytest.fixture
def report_checkpoint(monkeypatch):
    async def load(run_id, role, ref):
        assert run_id == "run"
        return {(ROLE, REF): ARTIFACT, (ROLE, TOOL_REF): RAW}.get((role, ref))

    monkeypatch.setattr(reporting, "load_memory", load)
    return RESEARCH


def test_empty_report_retries_and_truncation_requests_less_optional_detail(monkeypatch, report_checkpoint):
    requests = install_sequence(
        monkeypatch, Reply("   "), Reply("Partial report", status="length"), Reply(VALID_REPORT),
    )
    with observe_model_usage() as usage:
        report = asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert report == VALID_REPORT
    assert len(requests) == usage["model_calls"] == 3
    assert requests[0].prompt == requests[1].prompt
    assert "The prior response was truncated" not in requests[1].prompt
    assert "The prior response was truncated. Condense optional detail" in requests[2].prompt
    assert all(not request.tools for request in requests)


@pytest.mark.parametrize("first,expected", [
    (BudgetExceeded("model_calls"), BudgetExceeded),
    (RunCancellationRequested(), RunCancellationRequested),
    (ModelInvocationError("PermissionDenied"), ModelInvocationError),
    (Reply("refused", status="content_filter"), ModelOutputError),
])
def test_report_does_not_retry_terminal_errors(monkeypatch, report_checkpoint, first, expected):
    requests = install_sequence(monkeypatch, first)
    with pytest.raises(expected):
        asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert len(requests) == 1


def test_unavailable_committed_research_stops_before_any_model_call(monkeypatch, report_checkpoint):
    async def absent(*_args):
        return None

    monkeypatch.setattr(reporting, "load_memory", absent)
    requests = install_sequence(monkeypatch)
    with pytest.raises(ExecutionControlError, match="Committed research result"):
        asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert not requests


def test_report_input_preserves_brief_conclusion_and_deduplicates_evidence():
    repeat = "RESEARCH_" + "2" * 20
    prompt, output, sources = report_input(
        BRIEF, RESEARCH, {REF: ARTIFACT, repeat: ARTIFACT}, {}, Configuration(),
    )
    assert BRIEF.markdown in prompt and RESEARCH.conclusion in prompt
    assert prompt.count(ARTIFACT["result"]["report"]) == 1
    assert sources == {REF, repeat}
    assert URL not in sources and output > 0


def test_only_authorized_originals_are_loaded(monkeypatch):
    forged = "TOOL_" + "a" * 64
    artifact = {**ARTIFACT, "result": {**ARTIFACT["result"], "evidence_refs": [TOOL_REF, forged]}}
    ref = research_result_reference("run", ROLE, artifact)
    research = ManagerResult(conclusion=f"Notice {TOOL_REF}. Unverified {forged}", research_refs=[ref])
    calls = []

    async def load(run_id, role, identity):
        calls.append((run_id, role, identity))
        return {ref: artifact, TOOL_REF: RAW}[identity]

    monkeypatch.setattr(reporting, "load_memory", load)
    artifacts, extracts = asyncio.run(reporting._load_research("run", research))
    assert calls == [("run", ROLE, ref), ("run", ROLE, TOOL_REF)]
    assert artifacts == {ref: artifact} and extracts == {TOOL_REF: RAW["output"]}
    prompt, _, sources = report_input(BRIEF, research, artifacts, extracts, Configuration())
    assert RAW["output"] in prompt and {TOOL_REF, URL} <= sources and forged not in sources


def test_report_input_caps_long_evidence_without_dropping_brief_or_conclusion():
    long = {**ARTIFACT, "result": {**ARTIFACT["result"], "report": "Evidence " * 10000}}
    cfg = Configuration(context_capacity_tokens=6000, final_report_model_max_tokens=3000)
    prompt, cap, _ = report_input(BRIEF, RESEARCH, {REF: long}, {}, cfg)
    assert BRIEF.markdown in prompt and RESEARCH.conclusion in prompt
    assert "Excerpt limited" in prompt and cap == 3000
    assert estimate_text_tokens(prompt) + cap <= cfg.context_capacity_tokens
    with pytest.raises(ModelOutputError, match="context window"):
        report_input(BRIEF, RESEARCH, {REF: long}, {}, Configuration(context_capacity_tokens=512))


def test_report_reads_all_committed_results_and_originals_and_only_clips_at_capacity(monkeypatch):
    memory = {}
    research_refs, original_refs, urls = [], [], []
    for index in range(7):
        url = f"https://example.test/source-{index}"
        raw = {**RAW, "call_id": f"tool-{index}", "output": f"{url} " + "Original evidence. " * (380 if index == 0 else 1)}
        tool_ref = tool_result_reference("run", ROLE, raw)
        artifact = {
            **ARTIFACT,
            "call_id": f"assignment-{index}",
            "result": {**ARTIFACT["result"], "report": f"Specialist report {index}.", "evidence_refs": [tool_ref]},
            "evidence_sources": {tool_ref: ROLE},
        }
        ref = research_result_reference("run", ROLE, artifact)
        memory[ref], memory[tool_ref] = artifact, raw
        research_refs.append(ref)
        original_refs.append(tool_ref)
        urls.append(url)

    reads = []

    async def load(run_id, role, ref):
        assert (run_id, role) == ("run", ROLE)
        reads.append(ref)
        return memory[ref]

    monkeypatch.setattr(reporting, "load_memory", load)
    research = ManagerResult(conclusion=RESEARCH.conclusion, research_refs=research_refs)
    artifacts, originals = asyncio.run(reporting._load_research("run", research))
    assert reads == research_refs + original_refs

    ample = Configuration(context_capacity_tokens=6000, final_report_model_max_tokens=1000)
    prompt, output, sources = report_input(BRIEF, research, artifacts, originals, ample)
    assert all(raw in prompt for raw in originals.values())
    assert all(result["result"]["report"] in prompt for result in artifacts.values())
    assert "Excerpt limited" not in prompt and output == 1000

    tight = ample.model_copy(update={"context_capacity_tokens": 2600})
    prompt, output, bounded_sources = report_input(BRIEF, research, artifacts, originals, tight)
    assert estimate_text_tokens(prompt) + output <= tight.context_capacity_tokens
    assert BRIEF.markdown in prompt and research.conclusion in prompt
    assert f"{research_refs[-1]}: {original_refs[-1]}" in prompt
    assert "Specialist report 6." in prompt
    assert urls[-1] not in prompt and "Excerpt limited" in prompt
    assert sources == bounded_sources == {*research_refs, *original_refs, *urls}
    sentence = f"See {original_refs[-1]} and [original notice]({urls[-1]})."
    assert mark_unverified_citations(sentence, bounded_sources) == sentence


def test_unknown_citations_are_marked_without_another_model_call(monkeypatch, report_checkpoint):
    draft = f"已核对[通知]({URL})。另见[传言](https://unverified.test/x) 和 TOOL_invented。"
    requests = install_sequence(monkeypatch, Reply(draft))
    result = asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert result == f"已核对[通知]({URL})。另见传言（来源未核实） 和 （来源未核实）。"
    assert len(requests) == 1
    assert mark_unverified_citations(f"（{URL}）", {URL}) == f"（{URL}）"
    assert mark_unverified_citations(f"[Notice](<{URL}/(draft)>)", {URL + "/(draft)"}) == f"[Notice](<{URL}/(draft)>)"
    assert mark_unverified_citations("[Notice][a]\n\n[a]: https://unverified.test/x", {URL}) == (
        "[Notice][a]\n\n[a]（来源未核实）"
    )


def test_unavailable_optional_original_is_marked_and_report_delivers(monkeypatch):
    async def load(_run_id, role, ref):
        return ARTIFACT if (role, ref) == (ROLE, REF) else None

    monkeypatch.setattr(reporting, "load_memory", load)
    requests = install_sequence(monkeypatch, Reply(f"Research {REF}. Original {TOOL_REF}."))
    report = asyncio.run(generate_report("run", BRIEF, RESEARCH, REPORT_CONFIG))
    assert report == f"Research {REF}. Original （来源未核实）."
    assert len(requests) == 1


def test_gap_report_can_deliver_without_sources_or_headings(monkeypatch):
    requests = install_sequence(monkeypatch, Reply("No source verified the target recall date."))
    research = ManagerResult(conclusion="The target notice was unavailable.", research_refs=[])
    assert asyncio.run(generate_report("run", BRIEF, research, REPORT_CONFIG)) == "No source verified the target recall date."
    assert len(requests) == 1
