"""The report receives exactly the committed research needed for delivery."""

import asyncio

import pytest
from budget_support import observe_model_usage
from sdk_model_support import Reply, install_sequence

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.runtime.agent_memory import tool_result_reference
from open_deep_research.state import (
    ApprovedBrief,
    ResearchArtifact,
    ResearchResult,
    ResearchReview,
    ReviewedResearch,
)
from open_deep_research.workflow import reporting
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    RunCancellationRequested,
)
from open_deep_research.workflow.reporting import (
    _load_research,
    generate_report,
    report_input,
    validate_report,
)

BRIEF = ApprovedBrief("# Approved scope\nResearch the recall date.", "brief")
ARTIFACT = ResearchArtifact(
    id="RESEARCH_11111111111111111111", role="public_signal", task="Read the recall notice",
    evidence_collected=True, tool_refs=[],
    result=ResearchResult(
        report="The recall date is 29 November. https://example.test/notice",
        findings=["29 November"], evidence_gaps=[],
    ),
)
REVIEW = ReviewedResearch(
    research_version="EVIDENCE_fixture",
    conclusion=ResearchReview(
        confirmed_findings=["Recall date"], question_conclusions=["Date: 29 November"],
        key_evidence=["https://example.test/notice"], unresolved_claims=[], conflicts=[],
        risks=[], recommendations=[], research_gaps=["Reach is unknown."],
    ),
)
REPORT_CONFIG = {"configurable": {"final_report_model": "openai:fixture"}}
VALID_REPORT = (
    "# Recall report\n\n## Findings\nDate verified by https://example.test/notice."
    "\n\n## Limitations\nReach is unknown."
)


@pytest.fixture
def report_checkpoint(monkeypatch):
    async def load(run_id, role, ref):
        assert (run_id, role, ref) == ("run", ARTIFACT.role, ARTIFACT.id)
        return ARTIFACT.model_dump(mode="json")

    monkeypatch.setattr(reporting, "load_memory", load)
    return {
        "review": REVIEW.model_dump(mode="json"),
        "artifacts": [{"id": ARTIFACT.id, "role": ARTIFACT.role}],
    }


@pytest.mark.parametrize(("first", "instruction"), [
    pytest.param("   ", "complete report as nonempty Markdown", id="empty"),
    pytest.param("Plain prose", "substantive text under at least two headings", id="markdown"),
    pytest.param(VALID_REPORT.replace(" by https://example.test/notice", ""),
                 "Cite the exact URLs or evidence reference IDs", id="missing-citation"),
    pytest.param(VALID_REPORT.replace("example.test", "unverified.test"),
                 "Remove unsupported references", id="invalid-citation"),
])
def test_report_repairs_recoverable_output_with_a_second_model_call(
    monkeypatch, report_checkpoint, first, instruction,
):
    requests = install_sequence(monkeypatch, Reply(first), Reply(VALID_REPORT))
    with observe_model_usage() as usage:
        result = asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert result == VALID_REPORT
    assert len(requests) == usage["model_calls"] == 2
    assert "Corrections for this attempt" not in requests[0].prompt
    assert instruction in requests[1].prompt
    assert all("2000–4000" in request.prompt and not request.tools for request in requests)


def test_only_truncation_shortens_the_report_within_the_shared_attempt_limit(monkeypatch, report_checkpoint):
    requests = install_sequence(
        monkeypatch, Reply(""), Reply("Partial report", status="length"), Reply(VALID_REPORT),
    )
    assert asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG)) == VALID_REPORT
    assert len(requests) == 3
    assert "2000–4000" in requests[0].prompt and "2000–4000" in requests[1].prompt
    assert "1200–2000" in requests[2].prompt
    assert "complete report as nonempty Markdown" in requests[2].prompt


@pytest.mark.parametrize(("first", "expected"), [
    pytest.param(BudgetExceeded("model_calls"), BudgetExceeded, id="budget"),
    pytest.param(RunCancellationRequested("Run cancelled"), RunCancellationRequested, id="cancel"),
    pytest.param(ExecutionControlError("Ownership lost"), ExecutionControlError, id="ownership"),
    pytest.param(Reply("Filtered report", status="content_filter"), ModelOutputError, id="filter"),
    pytest.param(RuntimeError("Unknown provider failure"), ModelInvocationError, id="unknown"),
])
def test_report_does_not_retry_terminal_errors(monkeypatch, report_checkpoint, first, expected):
    requests = install_sequence(monkeypatch, first)
    with pytest.raises(expected):
        asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert len(requests) == 1


def test_unavailable_committed_research_stops_before_any_model_call(monkeypatch, report_checkpoint):
    async def absent(*args):
        return None

    monkeypatch.setattr(reporting, "load_memory", absent)
    requests = install_sequence(monkeypatch)
    with pytest.raises(ExecutionControlError, match="Committed research artifact"):
        asyncio.run(generate_report("run", BRIEF, report_checkpoint, REPORT_CONFIG))
    assert not requests


def test_report_input_preserves_brief_conclusion_and_deduplicates_evidence():
    repeat = ARTIFACT.model_copy(update={"id": "RESEARCH_22222222222222222222"})
    prompt, output, sources, require_sources = report_input(
        BRIEF, REVIEW, [ARTIFACT, repeat], {}, Configuration(), "2000–4000",
    )
    assert BRIEF.markdown in prompt and REVIEW.conclusion.model_dump_json() in prompt
    assert prompt.count(ARTIFACT.result.report) == 1
    assert sources == {ARTIFACT.id, repeat.id, "https://example.test/notice"}
    assert require_sources and output > 0


def test_only_accepted_cited_originals_are_loaded(monkeypatch):
    from open_deep_research.workflow import reporting

    raw = {"invocation_id": "invocation", "tool_name": "web_search", "call_id": "call", "output": "Verbatim original."}
    ref = tool_result_reference("run", ARTIFACT.role, raw)
    uncited = "TOOL_" + "a" * 64
    unaccepted = "TOOL_" + "b" * 64
    artifact = ARTIFACT.model_copy(update={"tool_refs": [ref, uncited]})
    review = REVIEW.model_copy(update={
        "conclusion": REVIEW.conclusion.model_copy(update={"key_evidence": [f"Notice {ref}", f"Unknown {unaccepted}"]})
    })
    checkpoint = {
        "review": review.model_dump(mode="json"),
        "artifacts": [{"id": artifact.id, "role": artifact.role}],
    }
    calls = []

    async def load(run_id, role, identity):
        calls.append((run_id, role, identity))
        return {artifact.id: artifact.model_dump(mode="json"), ref: raw}[identity]

    monkeypatch.setattr(reporting, "load_memory", load)
    stored_review, artifacts, extracts = asyncio.run(_load_research("run", checkpoint))
    assert calls == [("run", ARTIFACT.role, artifact.id), ("run", ARTIFACT.role, ref)]
    assert stored_review == review and artifacts == [artifact]
    assert extracts == {ref: "Verbatim original."}
    prompt, _, sources, _ = report_input(BRIEF, review, artifacts, extracts, Configuration(), "1200–2000")
    assert raw["output"] in prompt and ref in sources and unaccepted not in sources


def test_report_input_caps_long_evidence_without_dropping_brief_or_conclusion():
    long = ARTIFACT.model_copy(update={"result": ARTIFACT.result.model_copy(update={"report": "Evidence " * 10000})})
    cfg = Configuration(context_capacity_tokens=6000, final_report_model_max_tokens=3000)
    prompt, cap, _, _ = report_input(BRIEF, REVIEW, [long], {}, cfg, "2000–4000")
    assert BRIEF.markdown in prompt and REVIEW.conclusion.model_dump_json() in prompt
    assert "Evidence excerpt bounded" in prompt and cap == 3000
    with pytest.raises(ModelOutputError, match="context window"):
        report_input(BRIEF, REVIEW, [long], {}, Configuration(context_capacity_tokens=512), "2000–4000")


def test_report_validation_checks_known_sources_and_allows_source_free_gaps():
    body = "# Results\n\n## Conclusion\nUnknown.\n\n## Coverage\nNo official notice."
    validate_report(body, set())
    with pytest.raises(ModelOutputError, match="missing a source"):
        validate_report(body, {"https://example.test/notice"}, require_citation=True)
    with pytest.raises(ModelOutputError, match="unknown source"):
        validate_report(body + " See [notice](https://unverified.test/x).", set())
    with pytest.raises(ModelOutputError, match="closed code fences"):
        validate_report(body + "\n\x60\x60\x60python\nfragment")
    validate_report(
        body + " See [notice](https://example.test/notice).",
        {"https://example.test/notice"},
        require_citation=True,
    )


def test_context_only_evidence_does_not_force_a_citation_in_a_gap_report():
    gap = REVIEW.model_copy(update={
        "conclusion": REVIEW.conclusion.model_copy(update={
            "confirmed_findings": [],
            "question_conclusions": ["The target recall date could not be verified."],
            "key_evidence": [],
        }),
    })
    _, _, supplied, required = report_input(BRIEF, gap, [ARTIFACT], {}, Configuration(), "2000–4000")
    assert "https://example.test/notice" in supplied and not required
    validate_report(
        "# Recall inquiry\n\n## Conclusion\nDate unverified.\n\n## Coverage\nThe notice was unavailable.",
        supplied, require_citation=required,
    )
