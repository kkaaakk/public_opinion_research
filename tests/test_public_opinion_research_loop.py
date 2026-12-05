"""The executor preserves useful and empty tool results and surfaces failures."""

import pytest

from open_deep_research.runtime.tool_executor import _result_text, _ToolRejected


@pytest.mark.parametrize(("tool", "observation"), [
    ("get-dataset-items", "[]"),
    ("rag_search", "No relevant local knowledge was found."),
    ("load_skill", "Use this reference."),
    ("web_search", "Source https://example.test/report"),
])
def test_successful_tool_output_is_available_for_the_agent_to_assess(tool, observation):
    assert _result_text(tool, observation) == observation


@pytest.mark.parametrize(("tool", "error"), [
    ("get-company", '{"isError":true,"message":"quota exceeded"}'),
    ("rag_search", "Local RAG search failed: service unavailable."),
])
def test_tool_failures_are_distinct_from_missing_evidence(tool, error):
    with pytest.raises(_ToolRejected):
        _result_text(tool, error)
