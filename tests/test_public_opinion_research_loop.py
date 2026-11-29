import pytest

from open_deep_research.runtime.agent_tool import _has_evidence


@pytest.mark.parametrize(
    "tool,domain,observation,expected",
    [
        ("get-actor-run", "social_media", '{"status":"SUCCEEDED"}', False),
        ("get-dataset-items", "social_media", "[]", False),
        ("get-dataset-items", "social_media", '[{"text":"A cited post"}]', True),
        ("rag_search", "rag", "No relevant local knowledge was found.", False),
        ("rag_search", "rag", "[SOURCE: internal.md] Known policy.", True),
        ("load_skill", "core", "Use this reference.", False),
        ("web_search", "web_search", "No valid search results", False),
        ("web_search", "web_search", "Source https://example.test/report", True),
    ],
)
def test_evidence_status_depends_on_actual_tool_observations(tool, domain, observation, expected):
    assert _has_evidence(tool, domain, observation) is expected
